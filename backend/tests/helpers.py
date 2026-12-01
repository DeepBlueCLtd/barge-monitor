import asyncio

import httpx

from barge.accounts import basic, password_of
from barge.api import V, create_app
from barge.runtime import Runtime
from barge.store import log_output

HOLD_S = 0.01  # unused with SensorThings (a Task's POST answers at once); kept for the runtime's argument


class Rig:
    """The application over a runtime, called in-process. ``folder``: a data folder for the CSV importer (none:
    an empty one); ``models=False`` runs no in-process models. There is no clock to set: the 4.1 simulation clock
    is retired (D-320). Mission A is imported silently at startup, as the page does with ``?mission-a`` (D-366)."""

    def __init__(self, capture=True, user="owner", models=True, **kw):
        kw.setdefault("silent_import", True)
        self.user = user
        self.rt = Runtime(capture=capture, local_models=models, hold_s=HOLD_S, **kw)
        self.app = create_app(self.rt)
        self.ready()

    def ready(self):
        """The server answers, the importer holds its subscription and every in-process model is live."""
        rt = self.rt
        for _ in range(10000):
            if rt.server and rt.server.ready and rt.importer.subscribed and (rt.local is None or rt.local.live):
                return
            rt.tick()
        raise AssertionError("the server, the importer and the models never became ready")

    def step(self, n=1):
        """Let the back end's loop run (pushed commands, imports)."""
        for _ in range(n):
            self.rt.tick()

    def cap(self, uid, input_name, user=None) -> int:
        """A TaskingCapability's id, by its Thing's uid and its ``properties/inputName``."""
        tid = self.systems(user)[uid]
        caps = self.get(f"{V}/Things({tid})/TaskingCapabilities", user=user)[1]["value"]
        return next(c["@iot.id"] for c in caps if c["properties"]["inputName"] == input_name)

    def command(self, uid, input_name, params, user=None):
        """Create a Task (answered at once, as FROST does); returns the response. ``task_id(resp)`` is its id."""
        return self.request("POST", f"{V}/TaskingCapabilities({self.cap(uid, input_name, user)})/Tasks",
                            json={"taskingParameters": params}, user=user)

    def reports(self, task_id, user=None):
        """A Task's status reports, oldest first: the observations on any ``status`` Datastream whose result names
        it, as their results (``task``, ``code``, ``message``) with ``time``."""
        out = []
        for d in self.get(f"{V}/Datastreams", {"$filter": "properties/outputName eq 'status'", "$top": "1000"},
                          user=user)[1]["value"]:
            for o in self.get(f"{V}/Datastreams({d['@iot.id']})/Observations",
                              {"$filter": f"result/task eq {task_id}", "$orderby": "id asc", "$top": "1000"},
                              user=user)[1]["value"]:
                out.append(dict(o["result"], time=o["phenomenonTime"], id=o["@iot.id"]))
        return sorted(out, key=lambda x: x["id"])

    def wait(self, task_id, steps=200, user=None):
        """Tick until the Task's outcome is final; its status reports, oldest first."""
        st = []
        for _ in range(steps):
            st = self.reports(task_id, user)
            if st and st[-1]["code"] in ("COMPLETED", "FAILED", "REJECTED"):
                return st
            self.step()
        raise AssertionError(f"task {task_id} never finished: {st}")

    def dataset(self, file_prefix):
        """The id of the current (not superseded) dataset imported from a file whose name starts so."""
        return next(d["id"] for d in reversed(list(self.rt.importer.datasets.values()))
                    if d["file"].startswith(file_prefix) and not d["superseded"])

    def auth(self, user=None) -> dict:
        user = user or self.user
        return {"Authorization": basic(user, password_of(user))}

    def request(self, method, path, params=None, json=None, headers=None, user=None):
        """A request as ``user`` (the owner unless said otherwise); ``user=False`` sends no credentials."""
        if user is not False:
            headers = {**self.auth(user or None), **(headers or {})}

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t") as c:
                return await c.request(method, path, params=params, json=json, headers=headers)
        return asyncio.run(go())

    def get(self, path, params=None, user=None):
        r = self.request("GET", path, params, user=user)
        try:
            body = r.json() if r.content else None
        except ValueError:
            body = r.text
        return r.status_code, body, r

    def systems(self, user=None) -> dict:
        """uid -> Thing id, by discovery (flat Things, ``properties/uid``)."""
        _, body, _ = self.get(f"{V}/Things", {"$top": "1000", "$orderby": "id desc"}, user=user)
        return {t["properties"]["uid"]: t["@iot.id"] for t in body["value"]}  # the lowest id wins, as clients use it

    def sid(self, name: str) -> int:
        """A Thing's id from the last part of its uid (``bow``, ``summaries``, ``models``)."""
        sy = self.systems()
        return next(i for u, i in sy.items() if u.rsplit(":", 1)[-1] == name)

    def ds(self, system, output, user=None):
        """A datastream under a Thing by ``properties/outputName``: the entity, with ``id`` its path
        (``MultiDatastreams(n)`` or ``Datastreams(n)``)."""
        kind = "Datastreams" if log_output(output) else "MultiDatastreams"
        tid = self.systems(user)[system] if str(system).startswith("urn:") else self.sid(system)
        _, body, _ = self.get(f"{V}/Things({tid})/{kind}", {"$top": "1000"}, user=user)
        d = next(d for d in body["value"] if d["properties"]["outputName"] == output)
        return dict(d, id=f"{kind}({d['@iot.id']})")

    def obs(self, ds_path, params=None, user=None):
        """Observations as records ``{"time", field...}`` in time order (what the SWE JSON lists were):
        ``ds_path`` is ``ds()``'s ``id``. ``params`` may carry ``phenomenonTime`` (``a/b``) and ``limit``."""
        params = dict(params or {})
        limit = params.pop("limit", None)
        q = {"$resultFormat": "dataArray", "$orderby": "phenomenonTime asc", "$top": str(min(int(limit or 50000), 50000))}
        if "phenomenonTime" in params:
            a, b = params.pop("phenomenonTime").split("/")
            q["$filter"] = f"phenomenonTime ge {a}" + ("" if b == ".." else f" and phenomenonTime le {b}")
        q.update(params)
        kind = ds_path.split("(", 1)[0]
        _, meta, _ = self.get(f"{V}/{ds_path}", user=user)
        props = meta["properties"]
        names = [f["name"] for f in (props.get("fields") or props.get("resultSchema", {}).get("fields", []))]
        path, out = f"{V}/{ds_path}/Observations", []
        while path:
            st, body, _ = self.get(path, q, user=user)
            assert st == 200, (ds_path, st, body)
            for block in body["value"]:
                comp = block["components"]
                for row in block["dataArray"]:
                    o = dict(zip(comp, row))
                    t = o["phenomenonTime"].split("/")[0]
                    res = o["result"]
                    out.append({"time": t, **(dict(zip(names, res)) if kind == "MultiDatastreams" else dict(res or {}))})
            nxt = body.get("@iot.nextLink")
            if limit is not None or not nxt:
                break
            path, q = nxt[nxt.index("/v1.1/"):], None  # the link carries every option
        return out[:int(limit)] if limit is not None else out


def task_id(resp) -> int:
    loc = resp.headers["location"]
    return int(loc[loc.rindex("(") + 1:-1])
