"""AT-24, AT-27: the one contract suite against the JavaScript stand-in (PR-04).

The stand-in runs in Node behind a tiny HTTP server (web/scripts/standin-server.mjs),
over the same data folder the Python back end reads (FR-06d). Skipped, with the reason,
when Node or the web dependencies are missing: install them with ``cd web && npm ci``.
AT-27 (both back ends return identical values from the same files) is the importer test
below; the 4.1 pre-calculated history it was checked on is retired (D-320).
"""
import asyncio
import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest

from contract_suite import suite

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "web" / "scripts" / "standin-server.mjs"


def _why_skip():
    if not shutil.which("node"):
        return "node is not installed: the stand-in runs in Node for the contract suite"
    if not (ROOT / "web" / "node_modules" / "esbuild").exists():
        return "web/node_modules/esbuild is missing: run npm ci in web/"
    return None


class Standin:
    def __init__(self, proc, port, startup_ms):
        self.proc, self.port, self.startup_ms = proc, port, startup_ms
        self.base = f"http://127.0.0.1:{port}/"
        self.lines: list[str] = []
        self._cv = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            with self._cv:
                self.lines.append(line.strip())
                self._cv.notify_all()

    def control(self, action, arg=None, timeout=10.0) -> dict:
        """A control action (docs/v4-interfaces.md §8); returns the control state."""
        with self._cv:
            n = len(self.lines)
            self.proc.stdin.write(json.dumps({"action": action, "arg": arg}) + "\n")
            self.proc.stdin.flush()
            end = time.monotonic() + timeout
            while True:
                for line in self.lines[n:]:
                    if line.startswith("STATE "):
                        return json.loads(line[6:])
                    if line.startswith("ERROR "):
                        raise RuntimeError(line)
                left = end - time.monotonic()
                assert left > 0, "no answer to the control action"
                self._cv.wait(left)


@pytest.fixture(scope="module")
def standin(data_folder):
    why = _why_skip()
    if why:
        pytest.skip(why)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    proc = subprocess.Popen(["node", str(SCRIPT), "--port", str(port), "--hold", "0.5", "--folder", str(data_folder), "--mission-a"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=ROOT)
    try:
        deadline = time.monotonic() + 180
        startup = None
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            if line.startswith("READY "):
                startup = int(line.split()[2])
                break
        assert startup is not None, f"the stand-in did not start (exit code {proc.poll()})"
        yield Standin(proc, port, startup)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


from tests.test_contract_uvicorn import Client  # noqa: E402 - the same client: real HTTP, MQTT over /mqtt
from barge.accounts import basic  # noqa: E402

OWNER = {"Authorization": basic("owner", "demo-owner")}


def test_contract_suite_against_the_standin(standin):
    """AT-24: the same suite as test_contract_uvicorn.py, unchanged."""
    results = asyncio.run(suite.run(Client(standin.base)))
    failed = [r for r in results if r["outcome"] != "passed"]
    assert not failed, failed
    print(f"stand-in startup over the data folder: {standin.startup_ms} ms")


def _answers(c) -> httpx.Response:
    for _ in range(200):
        try:
            return c.get("v1.1")
        except httpx.TransportError:
            time.sleep(0.05)
    raise AssertionError("the stand-in never answered again")


def test_starting_and_down_answer_nothing_and_no_instance_identifier(standin):
    """§9.1 (4.7): no 503 and no instance identifier; while starting and while down, no answer at all."""
    c = httpx.Client(base_url=standin.base, timeout=30, headers=OWNER)
    r = c.get("v1.1")
    assert r.status_code == 200 and "x-server-instance" not in r.headers and "etag" not in r.headers
    state = standin.control("restart-server")
    assert state["backend"] == "standin" and state["server"] == "waiting"
    r = _answers(c)
    assert r.status_code == 200 and "x-server-instance" not in r.headers
    standin.control("down")
    with pytest.raises(httpx.TransportError):
        c.get("v1.1")
    standin.control("up")
    assert _answers(c).status_code == 200


def _things(c, p) -> dict:
    """uid -> Thing id (the lowest id wins)."""
    body = c.get(p + "v1.1/Things", params={"$top": "1000", "$orderby": "id desc"}).json()
    return {t["properties"]["uid"]: t["@iot.id"] for t in body["value"]}


def _streams(c, p, tid, kind=None) -> list:
    """A Thing's Datastreams and MultiDatastreams, each with ``kind``."""
    out = []
    for k in ((kind,) if kind else ("Datastreams", "MultiDatastreams")):
        for d in c.get(f"{p}v1.1/Things({tid})/{k}", params={"$top": "1000"}).json()["value"]:
            out.append(dict(d, kind=k))
    return out


def _stream(c, p, tid, output) -> dict:
    return next(d for d in _streams(c, p, tid) if d["properties"]["outputName"] == output)


def _rows(c, p, d, params=None) -> list:
    """Observations as dataArray rows, following @iot.nextLink."""
    path = f"{p}v1.1/{d['kind']}({d['@iot.id']})/Observations"
    q = {"$resultFormat": "dataArray", "$select": "phenomenonTime,result", "$orderby": "id asc", "$top": "50000",
         **(params or {})}
    out = []
    while path:
        body = c.get(path, params=q).json()
        out += [r for b in body["value"] for r in b["dataArray"]]
        nxt = body.get("@iot.nextLink")
        if not nxt or "$top" in (params or {}):
            break
        path, q = p + nxt[nxt.index("v1.1/"):], None
    return out


def _described(d) -> dict:
    """What a datastream declares, without its identifiers and links."""
    return {k: v for k, v in d.items() if not k.startswith("@iot") and "@iot.navigationLink" not in k and k != "kind"}


def test_a_role_change_takes_effect_on_the_next_request(standin):
    """FR-116, D-151, through the admin stub's control action (set-role): the CO₂ analyser is absent to a role
    without emissions, there on the next request after the change (the Projects plugin, §9.3)."""
    friend = httpx.Client(base_url=standin.base, timeout=30, headers={"Authorization": basic("friend", "demo-friend")})
    owner = httpx.Client(base_url=standin.base, timeout=30, headers=OWNER)
    co2 = _things(owner, "")["urn:x-barge:sensor:stern:co2"]
    path = f"v1.1/Things({co2})/MultiDatastreams"
    assert friend.get(path).status_code == 404
    standin.control("set-role", {"user": "friend", "role": "viewer-emissions"})
    try:
        assert friend.get(path).status_code == 200
    finally:
        standin.control("set-role", {"user": "friend", "role": "viewer"})
    assert friend.get(path).status_code == 404


def test_the_importer_is_the_same_in_both_back_ends(standin, data_folder):
    """PR-06: the stand-in's importer is the Python one's twin. Over the same folder, Mission A (imported silently)
    and Mission C (imported on request) are served identically: catalogue, identifiers, datastreams, observations."""
    from fastapi.testclient import TestClient

    from barge.api import create_app
    from barge.runtime import Runtime

    rt = Runtime(folder=data_folder, silent_import=True)
    while not (rt.running and rt.importer.subscribed):
        rt.tick()
    c_file = "MISSION_C_20310421.csv"
    entry = next(f for f in rt.importer.listing if f["file"] == c_file)
    rt.loop.run_until_complete(rt.importer.import_file(entry))
    py = TestClient(create_app(rt), headers=OWNER)
    js = httpx.Client(base_url=standin.base, timeout=60, headers=OWNER)
    sy_py, sy_js = _things(py, "/"), _things(js, "")
    imp = "urn:x-barge:importer"
    assert sy_py[imp] == sy_js[imp]
    cat_py, cat_js = _stream(py, "/", sy_py[imp], "catalogue"), _stream(js, "", sy_js[imp], "catalogue")
    fold = lambda rows: {r[1]["file"]: r[1] for r in rows}  # noqa: E731 - the latest entry per file
    rows_js = _rows(js, "", cat_js)
    if not any(r[1]["file"] == c_file and r[1]["status"] == "imported" for r in rows_js):
        cap = js.get(f"v1.1/Things({sy_js[imp]})/TaskingCapabilities").json()["value"][0]
        js.post(f"v1.1/TaskingCapabilities({cap['@iot.id']})/Tasks",
                json={"taskingParameters": {"action": "import", "file": c_file}})
        for _ in range(100):
            rows_js = _rows(js, "", cat_js)
            if any(r[1]["file"] == c_file and r[1]["status"] == "imported" for r in rows_js):
                break
            time.sleep(0.1)
    rows_py = _rows(py, "/", cat_py)
    assert fold(rows_py) == fold(rows_js)
    datasets = [r["dataset"] for r in fold(rows_py).values() if r["status"] == "imported"]
    assert len(datasets) == 2
    for ds in datasets:
        for sensor in ("urn:x-barge:sensor:bow", "urn:x-barge:sensor:stern", "urn:x-barge:sensor:bow:co2", "urn:x-barge:sensor:stern:co2"):
            out = ("co2__" if sensor.endswith("co2") else "weather__") + ds
            a = _stream(py, "/", sy_py[sensor], out)
            b = _stream(js, "", sy_js[sensor], out)
            assert _described(a) == _described(b), (sensor, out)
            if ds.startswith("mission-a"):  # made before anything else: the same identifiers
                assert a["@iot.id"] == b["@iot.id"], (sensor, out)
            t0 = a["phenomenonTime"].split("/")[0]
            for params in ({"$top": "5000", "$orderby": "phenomenonTime asc"}, {"$top": "1", "$orderby": "id desc"},
                           {"$filter": f"phenomenonTime ge {t0}", "$top": "3", "$orderby": "phenomenonTime asc"}):
                assert _rows(py, "/", a, params) == _rows(js, "", b, params), (sensor, out, params)


def test_the_models_declare_the_same_outputs_in_both_back_ends(standin, data_folder):
    """PR-06, §10: the stand-in's models are the Python ones' twins in what they publish. On Mission A each core model
    declares the same datastreams with the same schemas, and logs a complete run 1. Values may differ: the stand-in's
    methods are simpler (FR-06e)."""
    from fastapi.testclient import TestClient

    from barge.api import create_app
    from barge.runtime import Runtime

    rt = Runtime(folder=data_folder, local_models=True, silent_import=True)
    while not (rt.running and rt.local.live and all(r.completed for r in rt.local.runners)):
        rt.tick()
    py = TestClient(create_app(rt), headers=OWNER)
    js = httpx.Client(base_url=standin.base, timeout=60, headers=OWNER)
    sy_py, sy_js = _things(py, "/"), _things(js, "")
    a = next(d["id"] for d in rt.importer.datasets.values() if d["file"].startswith("MISSION_A"))
    for m in ("data-cleanse", "summaries", "analysis"):
        for uid in (f"urn:x-barge:process:{m}", f"urn:x-barge:process:{m}:restricted"):
            outs = {}
            for c, p, sy in ((py, "/", sy_py), (js, "", sy_js)):
                log, items = [], []
                for _ in range(600):  # the stand-in processes in the background
                    items = [x for x in _streams(c, p, sy[uid]) if x["properties"]["outputName"].endswith(a)]
                    runs = next((x for x in items if x["properties"]["outputName"] == f"runs__{a}"), None)
                    log = [r[1] for r in _rows(c, p, runs)] if runs else []
                    if uid.endswith(":restricted") or (log and log[-1]["status"] == "complete"):
                        break
                    time.sleep(0.1)
                if not uid.endswith(":restricted"):
                    assert log[-1]["status"] == "complete" and log[-1]["run_id"] == f"{m}-{a}-1", (p, m, log[-1:])
                outs[p] = {x["properties"]["outputName"]: _described(x) for x in items}
            for d in outs.values():  # the time a run covers differs: the stand-in's methods are simpler
                for x in d.values():
                    x.pop("phenomenonTime", None)
                    x.pop("resultTime", None)
            assert outs["/"] == outs[""], (uid, sorted(outs["/"]), sorted(outs[""]))
