"""The data server's store of entities: Things, Projects, (Multi)Datastreams, TaskingCapabilities, Tasks.

Like FROST-Server's database it outlives a server restart (decision D-11). Identifiers are integers,
one sequence per entity type as FROST's are (the Datastreams and MultiDatastreams share one here):
nobody may rely on them; clients find everything by ``properties/uid`` and ``properties/outputName``
(docs/v4-interfaces.md §6, §9.1).

Internally a Thing is still called a *system*, a Datastream or MultiDatastream a *datastream* (its
``kind`` says which: ``ds`` has one JSON result per observation, ``md`` an array in its fields' order),
a TaskingCapability a *control stream* and a Task a *command*: the importer and the server's
configuration were written in those words, and the SensorThings names are the API's (``api.py``).

Every datastream's observations are kept here, as columns. The CSV importer writes its datasets
**in bulk** (``append_cols``, FR-20a). Columns: numbers as float arrays (NaN for a
missing value), everything else as object arrays. Each observation also has an insertion
sequence, which is its ``@iot.id``: the latest is the one with the highest id.

Each entity carries its ``owner`` (the account that created it); a Thing carries its Projects, which
decide who reads it and who creates under it (``accounts.py``, §9.3).
"""
from __future__ import annotations

import asyncio

import numpy as np

NUMERIC = {"Quantity", "Count", "Boolean"}
URN = "urn:x-barge:"


class Ids:
    """Integer identifiers, a counter per entity type (FROST's are database sequences). They keep counting across
    Reset instance, so that an id a client still holds is not found rather than found as something else."""

    def __init__(self):
        self.n: dict[str, int] = {}

    def next(self, kind: str) -> int:
        k = self.n.get(kind, 0) + 1
        self.n[kind] = k
        return k


class Series:
    """Observations of one stored datastream, ordered by phenomenon time on reading."""

    def __init__(self, fields: list[dict]):
        self.types = {f["name"]: f["type"] for f in fields if f["name"] != "time"}
        self.t = np.empty(0)
        self.seq = np.empty(0, dtype=np.int64)
        self.cols: dict[str, np.ndarray] = {n: self._empty(ty) for n, ty in self.types.items()}
        self._rows: list[tuple] = []  # single observations not yet consolidated

    def __len__(self):
        self._flush()
        return len(self.t)

    @staticmethod
    def _empty(ty):
        return np.empty(0) if ty in NUMERIC or ty == "Time" else np.empty(0, dtype=object)

    def append_row(self, t: float, values: dict, seq: int) -> None:
        self._rows.append((t, seq, values))

    def append_cols(self, t: np.ndarray, cols: dict, seq: np.ndarray) -> None:
        """Many observations at once, as columns: the importer's bulk write (FR-20a)."""
        self._flush()
        t = np.asarray(t, dtype=float)
        if not len(t):
            return
        prev = self.t[-1] if len(self.t) else -np.inf
        self.t = np.concatenate([self.t, t])
        self.seq = np.concatenate([self.seq, np.asarray(seq, dtype=np.int64)])
        for n, ty in self.types.items():
            v = cols.get(n)
            if ty in NUMERIC or ty == "Time":
                col = np.full(len(t), np.nan) if v is None else np.asarray(v, dtype=float)
            else:
                col = np.empty(len(t), dtype=object)
                if v is not None:
                    col[:] = v
            self.cols[n] = np.concatenate([self.cols[n], col])
        if t[0] < prev or np.any(np.diff(t) < 0):
            order = np.argsort(self.t, kind="stable")
            self.t, self.seq = self.t[order], self.seq[order]
            for n in self.cols:
                self.cols[n] = self.cols[n][order]

    def _flush(self):
        if not self._rows:
            return
        rows, self._rows = self._rows, []
        t = np.array([r[0] for r in rows], dtype=float)
        prev = self.t[-1] if len(self.t) else -np.inf
        self.t = np.concatenate([self.t, t])
        self.seq = np.concatenate([self.seq, np.array([r[1] for r in rows], dtype=np.int64)])
        for n, ty in self.types.items():
            vals = [r[2].get(n) for r in rows]
            if ty in NUMERIC or ty == "Time":
                col = np.array([np.nan if v is None else v for v in vals], dtype=float)
            else:
                col = np.empty(len(vals), dtype=object)
                col[:] = vals
            self.cols[n] = np.concatenate([self.cols[n], col])
        if t.min() < prev or np.any(np.diff(t) < 0):
            order = np.argsort(self.t, kind="stable")
            self.t, self.seq = self.t[order], self.seq[order]
            for n in self.cols:
                self.cols[n] = self.cols[n][order]

    def range(self, t0: float, t1: float) -> tuple[int, int]:
        self._flush()
        return int(np.searchsorted(self.t, t0, "left")), int(np.searchsorted(self.t, t1, "right"))

    def latest(self) -> int | None:
        self._flush()
        return int(np.argmax(self.seq)) if len(self.seq) else None

    def span(self):
        self._flush()
        return (float(self.t[0]), float(self.t[-1])) if len(self.t) else None

    def take(self, idx, names=None) -> dict:
        self._flush()
        out = {"t": self.t[idx]}
        for n in (names if names is not None else self.cols):
            if n in self.cols:
                out[n] = self.cols[n][idx]
        return out


class Store:
    """Created resources. Everything is kept across restarts; only Reset instance deletes the whole store
    (FR-50a), and then a new one keeps counting identifiers, so that none is reused for something else."""

    def __init__(self, ids: Ids | None = None):
        self.ids = ids or Ids()
        self.projects: dict[int, dict] = {}
        self.systems: dict[int, dict] = {}  # Things
        self.features: dict[int, dict] = {}  # FeaturesOfInterest
        self.datastreams: dict[int, dict] = {}  # Datastreams (kind "ds") and MultiDatastreams (kind "md")
        self.controlstreams: dict[int, dict] = {}  # TaskingCapabilities
        self.commands: dict[int, dict] = {}  # Tasks
        self._seq = 0

    # --- projects (the Projects plugin, §9.3) ------------------------------------------------
    def add_project(self, name: str, public: bool, description: str = "") -> dict:
        old = self.project_by_name(name)
        if old is not None:
            return old
        pid = self.ids.next("project")
        p = {"id": pid, "name": name, "public": bool(public), "description": description}
        self.projects[pid] = p
        return p

    def project_by_name(self, name: str) -> dict | None:
        return next((p for p in self.projects.values() if p["name"] == name), None)

    def add_feature(self, uid: str, name: str, description: str = "", projects=()) -> dict:
        old = next((f for f in self.features.values() if f["uid"] == uid), None)
        if old is not None:
            return old
        fid = self.ids.next("feature")
        f = {"id": fid, "uid": uid, "name": name, "description": description, "projects": list(projects)}
        self.features[fid] = f
        return f

    # --- systems ------------------------------------------------------------------
    def system_by_uid(self, uid: str) -> dict | None:
        """The first Thing with this ``properties/uid`` (SensorThings does not keep it unique: a client looks up
        before it creates)."""
        return next((s for s in self.systems.values() if s["uid"] == uid), None)

    def add_system(self, uid, label, description="", feature="http://www.w3.org/ns/sosa/System", asset="Equipment",
                   parent=None, owner=None, projects=(), properties=None) -> tuple[dict, bool]:
        """Inside the server (its configuration and the importer): the Thing with this uid, made if it is not there.
        ``parent`` is the parent's uid (flat Things, the parent in properties). Through the API, POST always makes
        a new Thing, as FROST does (``create_system``)."""
        old = self.system_by_uid(uid)
        if old is not None:
            return old, False
        return self.create_system(uid, label, description, feature, asset, parent, owner, projects, properties), True

    def create_system(self, uid, label, description="", feature="http://www.w3.org/ns/sosa/System", asset="Equipment",
                      parent=None, owner=None, projects=(), properties=None) -> dict:
        sid = self.ids.next("system")
        s = {"id": sid, "uid": uid, "label": label, "description": description, "feature": feature, "asset": asset,
             "parent": parent, "owner": owner, "projects": list(projects), "properties": dict(properties or {})}
        self.systems[sid] = s
        return s

    def chain(self, sid: int | None) -> list[dict]:
        """A Thing and its ancestors by ``properties/parent``, nearest first."""
        out, seen = [], set()
        cur = self.systems.get(sid) if sid is not None else None
        while cur is not None and cur["id"] not in seen:
            seen.add(cur["id"])
            out.append(cur)
            cur = self.system_by_uid(cur["parent"]) if cur["parent"] else None
        return out

    # --- datastreams and control streams --------------------------------------------
    def add_datastream(self, system_id, output, name, schema, owner=None, kind=None) -> tuple[dict, bool]:
        """Inside the server: the datastream with this outputName under this Thing, made if it is not there.
        ``schema`` is a SWE Common DataRecord whose first field is the ``time`` (the phenomenonTime); ``kind`` is
        ``md`` (a MultiDatastream, one result value per other field) or ``ds`` (a Datastream with one JSON result:
        the logs, §6), by default as ``log_output`` says."""
        live = next((d for d in self.datastreams.values() if d["system"] == system_id and d["outputName"] == output),
                    None)
        if live is not None:
            return live, False
        return self.create_datastream(system_id, output, name, schema, owner, kind), True

    def create_datastream(self, system_id, output, name, schema, owner=None, kind=None, description="") -> dict:
        did = self.ids.next("datastream")
        d = {"id": did, "kind": kind or ("ds" if log_output(output) else "md"), "system": system_id,
             "outputName": output, "name": name, "description": description, "schema": schema, "owner": owner,
             "series": Series(schema["fields"]), "replaced": False}
        self.datastreams[did] = d
        return d

    def add_controlstream(self, system_id, input_name, name, schema, owner=None) -> tuple[dict, bool]:
        for c in self.controlstreams.values():
            if c["system"] == system_id and c["inputName"] == input_name:
                return c, False
        return self.create_controlstream(system_id, input_name, name, schema, owner), True

    def create_controlstream(self, system_id, input_name, name, schema, owner=None, description="") -> dict:
        cid = self.ids.next("controlstream")
        c = {"id": cid, "system": system_id, "inputName": input_name, "name": name, "description": description,
             "schema": schema, "owner": owner, "replaced": False}
        self.controlstreams[cid] = c
        return c

    def datastream(self, system_uid: str, output: str) -> dict | None:
        """The first datastream with this outputName under any Thing with this uid."""
        ids = {s["id"] for s in self.systems.values() if s["uid"] == system_uid}
        return next((d for d in self.datastreams.values() if d["system"] in ids and d["outputName"] == output), None)

    def controlstream(self, system_uid: str, input_name: str) -> dict | None:
        ids = {s["id"] for s in self.systems.values() if s["uid"] == system_uid}
        return next((c for c in self.controlstreams.values() if c["system"] in ids and c["inputName"] == input_name),
                    None)

    # --- observations ------------------------------------------------------------------
    def append_row(self, d: dict, t: float, values: dict) -> int:
        """One observation; returns its id."""
        self._seq += 1
        d["series"].append_row(t, values, self._seq)
        return self._seq

    def append_cols(self, d: dict, t, cols: dict) -> None:
        """Rows in bulk, inside the server (FR-20a): the CSV importer's write."""
        n = len(t)
        seq = np.arange(self._seq + 1, self._seq + 1 + n, dtype=np.int64)
        self._seq += n
        d["series"].append_cols(t, cols, seq)


def log_output(output: str) -> bool:
    """A log is a Datastream with one JSON result per observation (the plan's decision, 2026-12-01): the importer's
    catalogue, each model's runs logs, each receiver's status, and a workspace's data of interest. Everything else is
    a MultiDatastream, its result an array in its fields' order."""
    return output in ("catalogue", "status", "data-of-interest") or output.startswith("runs__")


class Subscription:
    """One subscription to an MQTT topic (§9.2): messages queue here until written to the stream.

    The queue belongs to the event loop the subscription was opened in; a command sent from another
    loop (the CPython tests run the models in a loop of their own) is handed over thread-safely."""

    def __init__(self, topic: str, account, model: str | None):
        self.topic = topic
        self.account = account
        self.model = model
        self.loop = asyncio.get_event_loop()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def put(self, item) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.queue.put_nowait(item)
        elif not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self.queue.put_nowait, item)
            except (AttributeError, NotImplementedError, RuntimeError):  # a loop without threads (Pyodide's)
                self.queue.put_nowait(item)

    def close(self):
        if not self.closed:
            self.closed = True
            self.put(None)


class Hub:
    """The MQTT broker's part (§9.2): a message on a topic goes to every subscriber at once; without one, nobody."""

    def __init__(self):
        self.subs: list[Subscription] = []

    def subscribe(self, sub: Subscription) -> Subscription:
        self.subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        sub.close()
        if sub in self.subs:
            self.subs.remove(sub)

    def subscribers(self, topic: str) -> list[Subscription]:
        return [s for s in self.subs if s.topic == topic and not s.closed]

    def close_all(self) -> None:
        """The server stopped: every subscription ends (§9.2); receivers resubscribe once it answers again."""
        for s in self.subs:
            s.close()
        self.subs = []
