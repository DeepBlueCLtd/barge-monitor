"""What every model is written against: the data server, over HTTP and MQTT only (docs/v4-interfaces.md §10.1).

``Api`` is the interface of §10.1: every method is one or more SensorThings API requests with the
model's **service credentials**, as a configured FROST-Server requires (§9.1, docs/sta-subset.md):

* a Thing found by ``properties/uid``, a datastream by ``properties/outputName``; ``POST`` always
  creates, so each is looked up before it is made, in the model's own Project;
* a record is a MultiDatastream (its result an array in its fields' order), a log a Datastream with a
  JSON result; ``null`` for a missing value; reads as ``dataArray``, following ``@iot.nextLink``;
* many observations in one ``CreateObservations`` request;
* a command is a **Task** on a TaskingCapability, published on MQTT (§9.2); the receiver validates every
  bound and reports ``REJECTED`` naming it, else ``ACCEPTED`` then ``COMPLETED``, each report an
  observation on its Thing's ``status`` Datastream; a Task's outcome is its latest report.

``Model`` and ``Runner`` are the 4.7 ones (§10.2): models follow no clock and no current dataset. The
runner finds datasets in the importer's catalogue, declares every datastream a model may publish for a
new one, then processes the **whole dataset** in windows aligned to its start, and logs each run's
progress in ``runs__{ds}``. Times are Unix seconds throughout.

The same model code runs in the browser, one model per worker (``web/src/workers/model.worker.ts``),
and in CPython in-process for the tests (``barge/local_models.py``): the same requests either way.
Models see only what the server serves: never the manifest (FR-37); scores come from the referee.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np

SOSA = "http://www.w3.org/ns/sosa/"
DEF = "https://deepbluecltd.github.io/barge-monitor/def/"
URN = "urn:x-barge:"
SAMPLING_TIME = "http://www.opengis.net/def/property/OGC/0/SamplingTime"
QUANTITIES = ["air_temperature", "apparent_wind_speed", "relative_humidity", "pressure",
              "apparent_wind_direction", "solar_irradiance", "water_temperature"]
UNITS = {"air_temperature": "Cel", "apparent_wind_speed": "m/s", "relative_humidity": "%", "pressure": "hPa",
         "apparent_wind_direction": "deg", "solar_irradiance": "W/m2", "water_temperature": "Cel",
         "co2": "[ppm]"}  # UCUM codes (D-195)
LABELS = {"air_temperature": "Air temperature", "apparent_wind_speed": "Wind speed", "relative_humidity": "Humidity",
          "pressure": "Pressure", "apparent_wind_direction": "Wind direction", "solar_irradiance": "Solar irradiance",
          "water_temperature": "Water temp", "co2": "CO₂"}
PRECIP = ["none", "drizzle", "rain", "showers"]
PAGE = 50_000  # observations asked for per request ($top; the deployment's maxTop, deploy/frost)
BATCH = 2_000  # observations per CreateObservations request (publish_many)
V = "/v1.1"
OM = "http://www.opengis.net/def/observationType/OGC-OM/2.0/"
OBS_TYPE = {"Quantity": OM + "OM_Measurement", "Count": OM + "OM_CountObservation",
            "Category": OM + "OM_CategoryObservation", "Boolean": OM + "OM_TruthObservation",
            "Text": OM + "OM_Observation", "Time": OM + "OM_Observation"}
FEATURE = URN + "feature:barge"  # the FeatureOfInterest every observation names (the server's configuration)


def log_output(output: str) -> bool:
    """A log is a Datastream with one JSON result (the catalogue, runs logs, status, data of interest); everything
    else is a MultiDatastream, its result an array in its fields' order (docs/sta-subset.md)."""
    return output in ("catalogue", "status", "data-of-interest") or output.startswith("runs__")


def project_for(uid: str) -> str:
    """The Project a model's Thing goes in (``barge/accounts.py``): ``model-{m}``, or ``model-{m}-restricted``."""
    rest = uid[len(URN + "process:"):]
    m, _, tail = rest.partition(":")
    return f"model-{m}-restricted" if tail == "restricted" else f"model-{m}"


def quoted(s: str) -> str:
    """A string literal in $filter (quotes doubled), URL-encoded."""
    return quote("'" + s.replace("'", "''") + "'", safe="")


def outcome(reports: list, task_id) -> dict | None:
    """A task's outcome: its latest status report (by id: reports are observations, in the order made)."""
    mine = [r for r in reports if r.get("task") == task_id]
    return mine[-1] if mine else None


class Unavailable(Exception):
    """The data server does not answer (starting, down, or not reachable): try again later."""


class Refused(Exception):
    """The data server refused the call."""


class NotFound(Refused):
    """The resource is not there (any more)."""


class Rejected(Exception):
    """A command the receiver refuses: reported as REJECTED, naming the bound (FR-27)."""


# --- SWE Common helpers -----------------------------------------------------------------------
def time_field(name="time", label="Time"):
    return {"type": "Time", "name": name, "label": label, "definition": SAMPLING_TIME,
            "uom": {"href": "http://www.opengis.net/def/uom/ISO-8601/0/Gregorian"}}


def quantity(name, label=None, uom=None, definition=None, lo=None, hi=None):
    q = {"type": "Quantity", "name": name, "label": label or LABELS.get(name, name),
         "definition": definition or DEF + name, "uom": {"code": uom or UNITS.get(name, "1")}}
    if lo is not None:
        q["constraint"] = {"type": "AllowedValues", "intervals": [[lo, hi]]}
    return q


def count(name, label, lo=None, hi=None):
    c = {"type": "Count", "name": name, "label": label, "definition": DEF + name}
    if lo is not None:
        c["constraint"] = {"type": "AllowedValues", "intervals": [[lo, hi]]}
    return c


def category(name, label, tokens, definition=None):
    return {"type": "Category", "name": name, "label": label, "definition": definition or DEF + name,
            "codeSpace": DEF + name, "constraint": {"type": "AllowedTokens", "values": list(tokens)}}


def text(name, label, tokens=None):
    t = {"type": "Text", "name": name, "label": label, "definition": DEF + name}
    if tokens:
        t["constraint"] = {"type": "AllowedTokens", "values": list(tokens)}
    return t


def boolean(name, label):
    return {"type": "Boolean", "name": name, "label": label, "definition": DEF + name}


def record(label, fields):
    return {"type": "DataRecord", "name": "record", "label": label, "fields": fields}  # SWE Common 3: a bound component carries a name


def measurement_fields():
    """The seven quantities, with the definitions of the raw parameters they come from."""
    return [quantity(p, LABELS[p], UNITS[p]) for p in QUANTITIES]


# --- times --------------------------------------------------------------------------------------
def iso(u: float) -> str:
    """Unix seconds as ISO 8601 UTC (whole seconds, or milliseconds when there is a fraction)."""
    u = float(u)
    if u == int(u):
        return str(np.datetime64(int(u), "s")) + "Z"
    return str(np.datetime64(int(round(u * 1000)), "ms")) + "Z"


def from_iso(values) -> np.ndarray:
    """ISO 8601 UTC times as Unix seconds."""
    if not len(values):
        return np.empty(0)
    a = np.array([v[:-1] if isinstance(v, str) and v.endswith("Z") else v for v in values], dtype="datetime64[ms]")
    return a.astype("int64") / 1000.0


def dataset_id(file: str, sha256: str) -> str:
    """The dataset id the importer gives a file (§6): ``<slug>-<h8>``."""
    stem = file[:-4] if file.lower().endswith(".csv") else file
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") + "-" + sha256[:8]


def _json_value(ty: str, v, to_iso):
    """One value as published: nan as JSON null (SensorThings)."""
    if isinstance(v, np.generic):
        v = v.item()
    if v is None or (isinstance(v, float) and v != v):
        return None
    if ty == "Quantity":
        return float(v)
    if ty == "Count":
        return int(v)
    if ty == "Boolean":
        return bool(v)
    if ty == "Time":
        return v if isinstance(v, str) else to_iso(v)
    return v

class Api:
    """What a model does with the data server (§10.1): SensorThings requests with its service credentials.

    ``transport(method, path, headers, body)`` makes one request and returns ``(status, headers, body)``, or raises
    ``Unavailable`` when there is no answer; ``path`` is relative to the server's root (``/v1.1/...``).
    ``stream(topic, headers)`` subscribes to an MQTT topic and returns ``(status, chunks)``, ``chunks`` an async
    iterator of bytes, one published entity per line (NDJSON): over the stand-in's ``/mqtt`` in the browser and in
    the tests, over MQTT itself against FROST (``deploy/frost/mqtt_stream.py``). A datastream or tasking capability
    is named by a key, ``"<Thing uid>|<outputName or inputName>"``, that outlives restarts.
    """

    def __init__(self, model_id: str, transport, user: str, password: str, stream=None, real=None):
        self.model = model_id
        self.user = user
        self.quiet = False
        self._transport = transport
        self._stream = stream
        self._real = real or time.time  # real time, Unix seconds: the runs log is stamped with it (§10.2)
        self._last_real = 0.0
        self._auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.retry_s = 1.0  # real seconds before resubscribing after the server went away
        self.reset()

    def reset(self) -> None:
        """Forget every identifier (after a server restart)."""
        self._systems: dict[str, int] = {}  # uid -> Thing id
        self._ids: dict[str, tuple] = {}  # key -> (entity set, id)
        self._types: dict[tuple, dict] = {}  # (entity set, id) -> {field: SWE type}, in the record's order
        self._made: dict[str, tuple] = {}  # key -> (what, Thing uid, body) of what this model created
        self._projects: dict[str, int] = {}
        self._thing_projects: dict[int, list] = {}
        self._feature: int | None = None

    def real(self) -> float:
        """Real time, Unix seconds, strictly increasing (a millisecond apart at least): two entries of a runs log
        never share a time (D-198)."""
        t = max(round(float(self._real()), 3), round(self._last_real + 0.001, 3))
        self._last_real = t
        return t

    def forget(self) -> None:
        """Drop every identifier found or made: they are looked up (or made) again on next use. After a restart
        they are the same; after Reset instance (FR-50a) they are gone, and new ones are made."""
        self._systems.clear()
        self._ids.clear()
        self._types.clear()
        self._projects.clear()
        self._thing_projects.clear()
        self._feature = None

    def iso(self, t: float) -> str:
        return iso(float(t))

    def times(self, values) -> np.ndarray:
        return from_iso(values)

    def tap(self, dst: str, summary: str, content=None) -> None:
        """Capture a call into, or a result out of, the scientific libraries (set by the host)."""

    def _headers(self, extra=None) -> dict:
        h = {"authorization": self._auth, "x-tap-model": self.model}
        if self.quiet:
            h["x-tap-quiet"] = "1"
        return {**h, **(extra or {})}

    async def request(self, method: str, path: str, body=None, ok=(200, 201)):
        headers = self._headers()
        raw = None
        if body is not None:
            raw = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
            headers["content-type"] = "application/json"
        status, rh, payload = await self._transport(method, path, headers, raw)
        if status not in ok:
            raise (NotFound if status == 404 else Refused)(f"{method} {path}: {status}")
        return status, {k.lower(): v for k, v in rh.items()}, payload

    async def _get(self, path: str):
        _, _, payload = await self.request("GET", path)
        return json.loads(payload)

    async def _pages(self, path: str) -> list:
        """Every entity of a collection, following ``@iot.nextLink``."""
        out = []
        while path:
            doc = await self._get(path)
            out += doc.get("value", [])
            path = _relative(doc.get("@iot.nextLink"))
        return out

    @staticmethod
    def _located(headers: dict) -> int:
        loc = headers["location"].rstrip("/")
        return int(loc[loc.rindex("(") + 1:-1])

    # --- discovery ----------------------------------------------------------------------------
    async def find_system(self, uid: str) -> int | None:
        """A Thing by ``properties/uid`` (the lowest id when there are several)."""
        if uid not in self._systems:
            doc = await self._get(f"{V}/Things?$filter=properties/uid%20eq%20{quoted(uid)}&$orderby=id%20asc&$top=1")
            if doc.get("value"):
                self._systems[uid] = doc["value"][0]["@iot.id"]
        return self._systems.get(uid)

    def _remember(self, key: str, kind: str, entity: dict) -> None:
        self._ids[key] = (kind, entity["@iot.id"])
        props = entity.get("properties") or {}
        fields = props.get("fields") if kind == "MultiDatastreams" else (props.get("resultSchema") or {}).get("fields")
        if fields is not None:
            self._types[(kind, entity["@iot.id"])] = {f["name"]: f["type"] for f in fields if f["name"] != "time"}

    async def find(self, system_uid: str, output_name: str) -> str | None:
        """The key of a datastream (a Datastream for a log, else a MultiDatastream), or None while it is not there."""
        sid = await self.find_system(system_uid)
        if sid is None:
            return None
        kind = "Datastreams" if log_output(output_name) else "MultiDatastreams"
        doc = await self._get(f"{V}/Things({sid})/{kind}?$filter=properties/outputName%20eq%20{quoted(output_name)}"
                              f"&$orderby=id%20asc&$top=1")
        if not doc.get("value"):
            return None
        key = f"{system_uid}|{output_name}"
        self._remember(key, kind, doc["value"][0])
        return key

    async def find_controlstream(self, system_uid: str, input_name: str) -> str | None:
        sid = await self.find_system(system_uid)
        if sid is None:
            return None
        doc = await self._get(f"{V}/Things({sid})/TaskingCapabilities?$filter=properties/inputName%20eq%20"
                              f"{quoted(input_name)}&$orderby=id%20asc&$top=1")
        if not doc.get("value"):
            return None
        key = f"{system_uid}|{input_name}"
        self._ids[key] = ("TaskingCapabilities", doc["value"][0]["@iot.id"])
        return key

    async def project(self, name: str) -> int:
        if name not in self._projects:
            doc = await self._get(f"{V}/Projects?$filter=name%20eq%20{quoted(name)}")
            if not doc.get("value"):
                raise NotFound(f"project {name} is not there")
            self._projects[name] = doc["value"][0]["@iot.id"]
        return self._projects[name]

    async def feature(self) -> int:
        """The FeatureOfInterest every observation names (FROST needs one: no Thing here has a Location)."""
        if self._feature is None:
            doc = await self._get(f"{V}/FeaturesOfInterest?$filter=properties/uid%20eq%20{quoted(FEATURE)}")
            if not doc.get("value"):
                raise NotFound("the feature of interest is not there")
            self._feature = doc["value"][0]["@iot.id"]
        return self._feature

    # --- registering (FR-28): look up, then create (SensorThings' POST always creates) --------------
    async def create_system(self, body: dict, parent_uid: str | None = None, project: str | None = None) -> int:
        """A Thing for ``body`` (``uniqueId``, ``label``, ``description``, ``definition``, ``assetType``): the one
        there, or a new one in its Project, its parent's uid in its properties."""
        uid = body["uniqueId"]
        sid = await self.find_system(uid)
        if sid is not None:
            return sid
        props = {"uid": uid, "definition": body.get("definition", SOSA + "System"),
                 "assetType": body.get("assetType", "Process")}
        if parent_uid:
            props["parent"] = parent_uid
        pid = await self.project(project or project_for(uid))
        _, rh, _ = await self.request("POST", f"{V}/Things", {
            "name": body["label"], "description": body.get("description") or body["label"], "properties": props,
            "Projects": [{"@iot.id": pid}]})
        sid = self._located(rh)
        self._systems[uid] = sid
        return sid

    def _uid_of(self, system_id: int) -> str:
        return next(u for u, i in self._systems.items() if i == system_id)

    async def thing_projects(self, system_id: int) -> list:
        """A Thing's Projects, as references: a new Sensor or Actuator goes in the same ones (FROST's Projects rule:
        an account creates one only in a Project where it holds ``create``)."""
        if system_id not in self._thing_projects:
            doc = await self._get(f"{V}/Things({system_id})/Projects?$select=id")
            self._thing_projects[system_id] = [{"@iot.id": p["@iot.id"]} for p in doc.get("value", [])]
        return self._thing_projects[system_id]

    def stream_body(self, uid: str, body: dict, projects=()) -> tuple[str, dict]:
        """The entity set and the body of a new datastream for a record (``name``, ``outputName``, ``schema``)."""
        out = body["outputName"]
        rec = body["schema"]
        fields = [f for f in rec["fields"] if not (f["type"] == "Time" and f["name"] == "time")]
        sensor = {"name": f"{self.model} procedure", "description": f"How {uid} makes its outputs",
                  "encodingType": "text/plain", "metadata": uid, "Projects": list(projects)}
        common = {"name": body.get("name", out), "description": body.get("description") or body.get("name", out),
                  "Sensor": sensor}
        if log_output(out):
            return "Datastreams", {**common, "observationType": OM + "OM_Observation",
                                   "unitOfMeasurement": {"name": None, "symbol": None, "definition": None},
                                   "ObservedProperty": {"name": out.split("__")[0], "definition": DEF + out.split("__")[0],
                                                        "description": rec.get("label", out)},
                                   "properties": {"outputName": out, "resultSchema": dict(rec, fields=fields)}}
        return "MultiDatastreams", {
            **common, "observationType": OM + "OM_ComplexObservation",
            "multiObservationDataTypes": [OBS_TYPE[f["type"]] for f in fields],
            "unitOfMeasurements": [_uom(f) for f in fields],
            "ObservedProperties": [{"name": f["name"], "definition": f.get("definition") or DEF + f["name"],
                                    "description": f.get("label", f["name"])} for f in fields],
            "properties": {"outputName": out, "fields": fields}}

    async def create_datastream(self, system_id: int, body: dict) -> str:
        uid = self._uid_of(system_id)
        key = f"{uid}|{body['outputName']}"
        self._made[key] = ("stream", uid, body)
        if await self.find(uid, body["outputName"]) is not None:
            return key
        kind, made = self.stream_body(uid, body, await self.thing_projects(system_id))
        _, rh, _ = await self.request("POST", f"{V}/Things({system_id})/{kind}", made)
        self._remember(key, kind, {"@iot.id": self._located(rh), "properties": made["properties"]})
        return key

    async def create_controlstream(self, system_id: int, body: dict) -> str:
        """A TaskingCapability (``name``, ``inputName``, ``schema``: its parameters), and its Thing's ``status``
        Datastream, where the receiver reports each Task's status."""
        uid = self._uid_of(system_id)
        name = body.get("inputName") or "settings"
        key = f"{uid}|{name}"
        self._made[key] = ("capability", uid, body)
        await self.create_datastream(system_id, {"name": f"Task status · {uid}", "outputName": "status",
                                                 "schema": master("status-record.json")})
        if await self.find_controlstream(uid, name) is not None:
            return key
        made = {"name": body.get("name", name), "description": body.get("description") or body.get("name", name),
                "taskingParameters": body["schema"], "properties": {"inputName": name},
                "Actuator": {"name": f"{self.model} actuator", "description": f"What carries out {uid}'s tasks",
                             "encodingType": "text/plain", "metadata": uid,
                             "Projects": await self.thing_projects(system_id)}}
        _, rh, _ = await self.request("POST", f"{V}/Things({system_id})/TaskingCapabilities", made)
        self._ids[key] = ("TaskingCapabilities", self._located(rh))
        return key

    async def _id(self, key: str) -> tuple:
        if key not in self._ids:
            if key in self._made:
                what, uid, body = self._made[key]
                sid = await self.find_system(uid)
                if sid is None:
                    raise NotFound(f"Thing {uid} is not there")
                if what == "stream":
                    await self.create_datastream(sid, body)
                else:
                    await self.create_controlstream(sid, body)
            else:
                uid, _, out = key.partition("|")
                if await self.find(uid, out) is None and await self.find_controlstream(uid, out) is None:
                    raise NotFound(f"{key} is not there")
        return self._ids[key]

    async def _on(self, key: str, call):
        """Run ``call((entity set, id))``; if the identifier has gone (Reset instance), look it up once more."""
        try:
            return await call(await self._id(key))
        except NotFound:
            self._ids.pop(key, None)
            self._systems.clear()
            return await call(await self._id(key))

    async def schema(self, key: str) -> dict:
        """{field: SWE type} of a datastream, as served (its record, without time)."""
        async def go(ref):
            if ref not in self._types:
                doc = await self._get(f"{V}/{ref[0]}({ref[1]})")
                self._remember(key, ref[0], doc)
            return self._types[ref]
        return await self._on(key, go)

    # --- observations ------------------------------------------------------------------------------
    def _columns(self, rows: list, types: dict, fields=None) -> dict:
        cols = {"t": self.times([r["time"] for r in rows])}
        for n, ty in types.items():
            if n == "time" or (fields is not None and n not in fields):
                continue
            vals = [r.get(n) for r in rows]
            if ty in ("Quantity", "Count", "Boolean"):
                cols[n] = np.array([np.nan if v is None else float(v) for v in vals], dtype=float)
            elif ty == "Time":
                cols[n] = np.array([np.nan if v is None else self.times([v])[0] for v in vals], dtype=float)
            else:
                a = np.empty(len(vals), dtype=object)
                a[:] = vals
                cols[n] = a
        return cols

    def _records(self, ref, rows) -> list:
        """dataArray rows ``[phenomenonTime, result]`` as records ``{"time", field...}``."""
        names = list(self._types.get(ref, {}))
        out = []
        if ref[0] == "MultiDatastreams":
            for t, res in rows:
                r = dict(zip(names, res or []))
                r["time"] = t.split("/")[0]
                out.append(r)
        else:
            for t, res in rows:
                r = dict(res) if isinstance(res, dict) else {}
                r["time"] = t.split("/")[0]
                out.append(r)
        return out

    async def _observations(self, ref, query: str) -> list:
        """Every observation a query names, as records, following ``@iot.nextLink``."""
        if ref not in self._types:
            self._remember("", ref[0], await self._get(f"{V}/{ref[0]}({ref[1]})"))
        path = (f"{V}/{ref[0]}({ref[1]})/Observations?$resultFormat=dataArray&$select=phenomenonTime,result"
                f"&$top={PAGE}&{query}")
        rows = []
        while path:
            doc = await self._get(path)
            for block in doc.get("value", []):
                rows += block.get("dataArray", [])
            path = _relative(doc.get("@iot.nextLink"))
        return self._records(ref, rows)

    async def read(self, key: str, t0: float, t1: float, fields=None) -> dict:
        """Observations with t0 <= time <= t1 as columns ``{"t": seconds, field: array}``; null becomes nan."""
        lo, hi = float(np.ceil(t0)), float(np.floor(t1))

        async def go(ref):
            types = await self.schema(key)
            if hi < lo:
                return self._columns([], types, fields)
            rows = await self._observations(ref, f"$filter=phenomenonTime%20ge%20{self.iso(lo)}%20and%20"
                                                 f"phenomenonTime%20le%20{self.iso(hi)}&$orderby=phenomenonTime%20asc")
            return self._columns(rows, types, fields)
        return await self._on(key, go)

    async def latest(self, key: str) -> dict | None:
        """The last observation made (the highest id), as a record."""
        async def go(ref):
            await self.schema(key)
            doc = await self._get(f"{V}/{ref[0]}({ref[1]})/Observations?$resultFormat=dataArray"
                                  f"&$select=phenomenonTime,result&$orderby=id%20desc&$top=1")
            rows = [r for b in doc.get("value", []) for r in b.get("dataArray", [])]
            return self._records(ref, rows)[0] if rows else None
        return await self._on(key, go)

    async def all(self, key: str) -> list:
        """Every observation, as records, in the order made."""
        async def go(ref):
            await self.schema(key)
            return await self._observations(ref, "$orderby=id%20asc")
        return await self._on(key, go)

    def _result(self, ref, types: dict, row: dict):
        if ref[0] == "MultiDatastreams":
            return [_json_value(ty, row.get(k), self.iso) for k, ty in types.items()]
        return {k: _json_value(ty, row[k], self.iso) for k, ty in types.items() if k in row}

    async def publish(self, key: str, row: dict) -> None:
        """One observation. ``row`` has ``t`` (seconds) or ``time`` (ISO)."""
        async def go(ref):
            types = await self.schema(key)
            t = row.get("time", row.get("t"))
            obs = {"phenomenonTime": t if isinstance(t, str) else self.iso(t), "result": self._result(ref, types, row),
                   "FeatureOfInterest": {"@iot.id": await self.feature()}}
            await self.request("POST", f"{V}/{ref[0]}({ref[1]})/Observations", obs)
        return await self._on(key, go)

    async def publish_many(self, key: str, cols: dict) -> int:
        """Columns as observations, ``BATCH`` to a ``CreateObservations`` request. Returns how many."""
        names = [k for k in cols if k != "t"]
        t = np.asarray(cols["t"], dtype=float)

        async def go(ref):
            types = await self.schema(key)
            fid = await self.feature()
            rows = []
            for i in range(len(t)):
                r = {k: cols[k][i] for k in names}
                rows.append([self.iso(t[i]), self._result(ref, types, r), fid])
            target = "MultiDatastream" if ref[0] == "MultiDatastreams" else "Datastream"
            for a in range(0, len(rows), BATCH):
                _, _, payload = await self.request("POST", f"{V}/CreateObservations", [{
                    target: {"@iot.id": ref[1]}, "components": ["phenomenonTime", "result", "FeatureOfInterest/id"],
                    "dataArray": rows[a:a + BATCH]}])
                if any(x == "error" for x in json.loads(payload)):
                    raise Refused(f"CreateObservations on {key}: a row was refused")
            return len(rows)
        return await self._on(key, go)

    # --- tasks (FR-27): over MQTT, validated by the receiver -------------------------------------------
    async def subscribe(self, cs_key: str, on_command, on_open=None) -> None:
        """Hold a subscription to the capability's MQTT topic (§9.2); resubscribe after any unreachability.
        Each Task reaches ``on_command`` as ``{"id", "parameters", "key"}`` (``key`` the capability's). ``on_open()``
        is awaited when it opens and ``on_open(closed=True)`` when it ends. Never returns."""
        while True:
            try:
                ref = await self._id(cs_key)
                # Subscribing is part of registering: counted, not drawn (§2); the Tasks published on it are drawn.
                status, chunks = await self._stream(f"v1.1/TaskingCapabilities({ref[1]})/Tasks",
                                                    self._headers({"x-tap-quiet": "1"}))
                if status != 200:
                    raise (NotFound if status == 404 else Refused)(f"subscribe: {status}")
                if on_open:
                    await on_open()
                buf = b""
                async for chunk in chunks:
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if line.strip():
                            task = json.loads(line)
                            await on_command({"id": task["@iot.id"], "parameters": task.get("taskingParameters") or {},
                                              "key": cs_key})
            except (Unavailable, Refused):
                pass
            if on_open:
                await on_open(closed=True)
            await asyncio.sleep(self.retry_s)

    @staticmethod
    def status_key(cs_key: str) -> str:
        return cs_key.partition("|")[0] + "|status"

    async def command_status(self, cs_key: str, task_id, status: str, message: str = "") -> None:
        """A status report on a Task: an observation on the ``status`` Datastream of the capability's Thing."""
        await self.publish(self.status_key(cs_key), {"t": self.real(), "task": task_id, "code": status,
                                                     "message": message})

    async def send_task(self, cs_key: str, parameters: dict) -> int:
        """Create a Task on a capability (what a client does to command a receiver)."""
        async def go(ref):
            _, rh, _ = await self.request("POST", f"{V}/TaskingCapabilities({ref[1]})/Tasks",
                                          {"taskingParameters": parameters})
            return self._located(rh)
        return await self._on(cs_key, go)

    async def command_outcome(self, cs_key: str, task_id) -> dict | None:
        """A Task's outcome, as a sender reads it: its latest status report, ``{task, code, message}``."""
        async def go(ref):
            await self.schema(ref_key)
            rows = await self._observations(ref, f"$filter=result/task%20eq%20{int(task_id)}&$orderby=id%20desc")
            return rows[0] if rows else None
        ref_key = self.status_key(cs_key)
        return await self._on(ref_key, go)

    # --- the importer's catalogue (§7) --------------------------------------------------------------
    async def catalogue(self) -> list[dict]:
        """The catalogue folded per file: the latest observation for each file is its current status (§7).
        Empty while there is no importer."""
        key = URN + "importer|catalogue"
        if key not in self._ids and await self.find(URN + "importer", "catalogue") is None:
            return []
        latest: dict[str, dict] = {}
        for r in await self.all(key):
            latest[r.get("file")] = r  # in the order made: the last one is current
        return list(latest.values())

    async def datasets(self) -> list[dict]:
        """Every dataset to process (§10.2): those whose file status is ``imported``, ``changed`` or ``superseded``,
        in the order they were imported, as ``{id, file, sha256, start, end}`` (Unix seconds)."""
        key = URN + "importer|catalogue"
        if key not in self._ids and await self.find(URN + "importer", "catalogue") is None:
            return []
        order: list[str] = []
        current: dict[str, dict] = {}
        for r in await self.all(key):  # in the order written: a dataset first appears when it is imported
            d = r.get("dataset")
            if d and r.get("status") in DATASET_STATUSES and r.get("start") and r.get("end"):
                if d not in current:
                    order.append(d)
                current[d] = r
        out = []
        for d in order:
            r = current[d]
            start, end = (float(x) for x in from_iso([r["start"], r["end"]]))
            out.append({"id": d, "file": r.get("file"), "sha256": r.get("sha256"), "start": start, "end": end})
        return out

    # --- the demonstrator's referee (scaffolding; FR-37) ---------------------------------------------
    async def score(self, kind: str, payload: dict) -> dict:
        _, _, body = await self.request("POST", f"/demonstrator/referee/{kind}", payload)
        return json.loads(body)


def _relative(link: str | None) -> str | None:
    """An absolute ``@iot.nextLink`` as a path from the server's root (``/v1.1/...``)."""
    if not link:
        return None
    i = link.find(V + "/")
    return link[i:] if i >= 0 else None


def _uom(f: dict) -> dict:
    code = (f.get("uom") or {}).get("code")
    if f.get("type") == "Quantity" and code:
        return {"name": code, "symbol": code, "definition": f"http://unitsofmeasure.org/ucum.html#para-{code}"}
    return {"name": None, "symbol": None, "definition": None}


# --- 4.7: models process each dataset on import (§10.2) ------------------------------------------
DATASET_STATUSES = ("imported", "changed", "superseded")  # a file status that names a dataset to process
SENSORS = ("bow", "stern")
DC = URN + "process:data-cleanse"
DECILE = 10  # a runs entry every 10 %


class NotReady(Exception):
    """A run's inputs are not there yet (Data cleanse's run on the dataset is not complete): tried again later."""


def _strip(x):
    if isinstance(x, dict):
        return {k: _strip(v) for k, v in x.items() if k != "description"}
    if isinstance(x, list):
        return [_strip(v) for v in x]
    return x


def master(name: str) -> dict:
    """A SWE Common master from ``contracts/swe`` (the masters are the one source of each schema, D-276), without
    its descriptions. In the browser the masters are unpacked beside the models; in CPython they are the repository's."""
    here = Path(__file__).resolve().parent
    for root in (here.parent / "contracts", here.parent.parent / "contracts"):
        p = root / "swe" / name
        if p.is_file():
            return _strip(json.loads(p.read_text()))
    raise FileNotFoundError(f"the master contracts/swe/{name} is not there")


# --- Data cleanse's output in blocks (D-280) ---------------------------------------------------------
def block_fields(names: list) -> list:
    """A cleaned block: one observation per window, each quantity's readings as a JSON array in a Text (D-280),
    as Analysis's correlation ``matrix`` is (§6). One observation per ``POST`` stays one observation."""
    fields = [time_field("time", "Start of the block"), text("run_id", "Run"),
              text("offsets", "Seconds from the start of the block, for each reading (JSON array)")]
    for n in names:
        fields.append({"type": "Text", "name": n, "definition": DEF + n,
                       "label": f"{LABELS.get(n, n)}, each reading (JSON array, {UNITS.get(n, '1')}; null where removed)"})
    fields.append(count("removed", "Readings removed in the block"))
    return fields


def _num(v) -> list:
    """Values as JSON numbers: whole numbers as integers, nan and infinities as null. Vectorised (D-342): a block is
    3,600 readings per field, and an element-wise loop was most of Data cleanse's time in Pyodide."""
    a = np.asarray(v, dtype=float).ravel()
    finite = np.isfinite(a)
    whole = np.zeros(a.shape, dtype=bool)
    whole[finite] = a[finite] == np.trunc(a[finite])
    if whole.all() and (a.size == 0 or np.abs(a).max() < 2.0 ** 53):
        return a.astype(np.int64).tolist()
    out = a.tolist()
    for i in np.flatnonzero(whole).tolist():
        out[i] = int(out[i])
    for i in np.flatnonzero(~finite).tolist():
        out[i] = None
    return out


def encode_block(t0: float, cols: dict, names: list, removed: int, run_id: str) -> dict:
    """Columns ``{"t": seconds, name: values}`` as one block observation (D-280)."""
    t = np.asarray(cols["t"], dtype=float)
    row = {"t": float(t0), "run_id": run_id, "offsets": json.dumps(_num(t - t0), separators=(",", ":")),
           "removed": int(removed)}
    for n in names:
        row[n] = json.dumps(_num(np.round(np.asarray(cols[n], dtype=float), 3)), separators=(",", ":"))
    return row


def decode_blocks(cols: dict, names: list, t0: float = -np.inf, t1: float = np.inf) -> dict:
    """Blocks as read (``Api.read``) back into columns ``{"t", name...}``, readings with t0 <= t < t1 only."""
    ts, out = [], {n: [] for n in names}
    for i, start in enumerate(np.asarray(cols.get("t", []), dtype=float)):
        off = np.asarray(json.loads(cols["offsets"][i] or "[]"), dtype=float)
        ts.append(start + off)
        for n in names:
            raw = cols.get(n)
            vals = json.loads(raw[i]) if raw is not None and raw[i] else [None] * len(off)
            out[n].append(np.array(vals, dtype=float))  # None becomes nan
    t = np.concatenate(ts) if ts else np.empty(0)
    keep = (t >= t0) & (t < t1)
    res = {"t": t[keep]}
    for n in names:
        res[n] = (np.concatenate(out[n]) if out[n] else np.empty(0))[keep]
    return res


class Run:
    """One run of a model on one dataset (§10.2): ``<model>-<dataset>-<n>``, with the settings it uses."""

    def __init__(self, model_id: str, ds: dict, n: int, settings: dict, restricted: bool = False,
                 start: float | None = None, end: float | None = None, command: str | None = None):
        self.ds = ds
        self.n = n
        self.id = f"{model_id}-{ds['id']}-{n}"
        self.settings = dict(settings)
        self.restricted = restricted  # its settings name CO₂: logged under the restricted subsystem (FR-112)
        self.start = ds["start"] if start is None else float(start)
        self.end = ds["end"] + 1.0 if end is None else float(end)  # exclusive
        self.command = command
        self.next: float | None = None  # the start of the next window; None until it starts
        self.logged = -1  # the last tenth logged
        self.source: str | None = None  # Data cleanse's run it reads (every other model, AT-15)
        self.state: dict = {}  # the model's own, for this run
        self.result: dict = {}  # fields the model adds to the complete entry
        self.renumber = False  # to be numbered again from the runs log (after a restart)

    @property
    def done_until(self) -> float:
        return self.start if self.next is None else min(self.next, self.end)

    @property
    def pct(self) -> int:
        span = max(self.end - self.start, 1.0)
        return int(min(100, max(0, (self.done_until - self.start) * 100 // span)))


def run_number(run_id) -> int:
    try:
        return int(str(run_id).rsplit("-", 1)[-1])
    except ValueError:
        return 0


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


class Model:
    """Subclass this (§10.1). A model declares its datastreams for a dataset in ``outputs`` and processes one
    window ``[t0, t1)`` of it in ``process``; the runner does everything else."""

    id = "model"
    label = "Model"
    description = ""
    window: float | None = 60.0  # seconds of data per window, aligned to the dataset's start; None: a run at once
    uses_co2 = False  # has a restricted subsystem for outputs derived from CO₂ (FR-112)
    restricted_runs = False  # some of its runs name CO₂ in their settings: a runs log under that subsystem too
    control = None  # (inputName, master file) or (inputName, label, fields): its tasking capability
    restricted_control = False  # the same capability on its restricted Thing too: Tasks naming CO₂ go there (FR-112a)
    defaults: dict = {}  # the settings of a run
    runs_master: str | None = None  # the master of its runs__{ds} record; None: a generic one
    reads_cleanse = True  # waits for Data cleanse's run on a dataset to be complete, and reads only its output

    def __init__(self):
        self.settings = dict(self.defaults)
        self.system = self.restricted = self.control_key = self.restricted_key = None

    @property
    def uid(self) -> str:
        return f"{URN}process:{self.id}"

    def system_body(self, restricted: bool = False) -> dict:
        return {"type": "SimpleProcess", "uniqueId": self.uid + (":restricted" if restricted else ""),
                "label": f"{self.label}, restricted outputs" if restricted else self.label,
                "description": "Outputs derived from CO₂ (restricted, FR-112)." if restricted else self.description,
                "definition": SOSA + "System", "assetType": "Process"}

    def control_spec(self):
        if not self.control:
            return None
        if len(self.control) == 2:
            name, file = self.control
            rec = master(file)
            return name, rec.get("label", name), rec["fields"]
        return self.control

    async def setup(self, api: Api) -> None:
        """Register (FR-28): its process system under Models, its restricted subsystem, its control stream."""
        self.system = await api.create_system(self.system_body(), URN + "process:models")
        self.restricted = await api.create_system(self.system_body(True), self.uid) if self.uses_co2 else None
        self.control_key = self.restricted_key = None
        spec = self.control_spec()
        if spec:
            name, label, fields = spec
            self.control_key = await api.create_controlstream(self.system, {
                "name": label, "inputName": name, "schema": record(label, fields)})
            if self.restricted is not None and self.restricted_control:
                # A Task carries no sender in SensorThings: who may ask for CO₂ is who may task this capability, in
                # the model's private Project (FR-112a, the FROST gate of 2026-12-01).
                self.restricted_key = await api.create_controlstream(self.restricted, {
                    "name": f"{label} (CO₂ sources)", "inputName": name, "schema": record(label, fields)})

    def runs_record(self) -> dict:
        if self.runs_master:
            return master(self.runs_master)
        fields = [time_field("time", "Time of the entry (real time)"), text("run_id", "Run"),
                  category("status", "Run status", ("processing", "complete")),
                  time_field("done_until", "Processed up to"), count("pct", "Progress, percent", 0, 100)]
        fields += [quantity(k, k.replace("_", " ").capitalize(), "1") for k, v in self.defaults.items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool)]
        return record(f"{self.label} runs", fields)

    async def declare(self, api: Api, ds: dict) -> bool:
        """Create every datastream it may publish for dataset ``ds``, restricted ones included, and ``runs__{ds}``.
        False while its inputs are not there yet."""
        if not await self.outputs(api, ds):
            return False
        rec = self.runs_record()
        await api.create_datastream(self.system, {"name": f"{self.label} runs · {ds['id']}",
                                                  "outputName": f"runs__{ds['id']}", "schema": rec})
        if self.restricted is not None and self.restricted_runs:
            await api.create_datastream(self.restricted, {"name": f"{self.label} runs · {ds['id']} (restricted)",
                                                          "outputName": f"runs__{ds['id']}", "schema": rec})
        return True

    async def outputs(self, api: Api, ds: dict) -> bool:
        """Create its output datastreams for a dataset; False while its inputs are not there."""
        return True

    def runs_key(self, ds_id: str, restricted: bool = False) -> str:
        return f"{self.uid}{':restricted' if restricted else ''}|runs__{ds_id}"

    async def process(self, api: Api, ds: dict, t0: float, t1: float, run: Run) -> None:
        """One window ``[t0, t1)`` of dataset ``ds`` in run ``run`` (its ``id`` and ``settings``)."""

    async def finish(self, api: Api, ds: dict, run: Run) -> None:
        """After the last window: anything published once per run, and ``run.result`` for the complete entry."""

    def wanted(self, ds: dict, complete: list) -> dict | None:
        """The settings of a run this dataset still needs, given its complete runs' entries; None for none.
        A model wants a complete run with its current settings."""
        mine = {k: v for k, v in self.settings.items() if isinstance(v, (int, float, str)) and not isinstance(v, bool)}
        for e in complete:
            if all(_same(e.get(k), v) for k, v in mine.items() if k in e):
                return None
        return dict(self.settings)

    def validate(self, api: Api, cmd: dict) -> None:
        """Check every parameter against its control stream's bounds; raise Rejected naming the bound (FR-27)."""
        spec = self.control_spec()
        if not spec:
            raise Rejected("this model takes no commands")
        params = cmd.get("parameters", {})
        for f in spec[2]:
            n = f["name"]
            if n not in params:
                raise Rejected(f"{n} is missing: every parameter is sent on every command")
            v = params[n]
            con = f.get("constraint") or {}
            if f["type"] in ("Quantity", "Count"):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise Rejected(f"{n} must be a number")
                if f["type"] == "Count" and int(v) != v:
                    raise Rejected(f"{n} must be a whole number")
                if con.get("intervals"):
                    lo, hi = con["intervals"][0]
                    if not lo <= v <= hi:
                        raise Rejected(f"{n}={v:g} is outside the schema's AllowedValues interval [{lo:g}, {hi:g}]")
            elif f["type"] in ("Category", "Text"):
                if not isinstance(v, str):
                    raise Rejected(f"{n} must be text")
                allowed = con.get("values")
                if allowed and v not in allowed:
                    raise Rejected(f"{n}={v!r} is not one of {', '.join(map(str, allowed))}")

    async def on_command(self, api: Api, cmd: dict) -> dict:
        """A validated command: the runs it asks for, as ``{"dataset": id, or None for every dataset, "settings",
        "restricted", "start", "end"}``. A settings command starts a new run over every dataset (§10.3)."""
        self.settings.update({k: v for k, v in cmd["parameters"].items() if k in self.settings})
        return {"dataset": None, "settings": dict(self.settings)}

    def entry(self, run: Run) -> dict:
        """What a runs entry carries besides its progress: the run's settings (FR-37)."""
        return dict(run.settings)

    # --- Data cleanse's output: what every model but Data cleanse reads (AT-15) ----------------------------
    async def cleanse_run(self, api: Api, ds_id: str) -> str | None:
        """Data cleanse's latest complete run on a dataset; None while it has none, or is processing one (§10.2)."""
        key = await api.find(DC, f"runs__{ds_id}")
        if key is None:
            return None
        rows = await api.all(key)
        if not rows or rows[-1].get("status") != "complete":
            return None
        return rows[-1]["run_id"]

    async def read_cleaned(self, api: Api, ds_id: str, source: str, t0: float, t1: float, run_id: str,
                           names: list | None = None) -> dict:
        """Data cleanse's readings of ``source`` (``bow``, ``stern``, ``co2-bow``, ``co2-stern``) with
        t0 <= time < t1, from run ``run_id``, as columns (D-280)."""
        co2 = source.startswith("co2-")
        key = await api.find(DC + (":restricted" if co2 else ""), f"cleaned-{source}__{ds_id}")
        if key is None:
            raise NotReady(f"cleaned-{source}__{ds_id} is not there")
        types = await api.schema(key)
        if names is None:
            names = [n for n, ty in types.items() if ty == "Text" and n not in ("run_id", "offsets")]
        width = BLOCK_MAX_S  # look back far enough for the block holding t0
        cols = await api.read(key, t0 - width, t1 - 0.001)
        keep = np.asarray([r == run_id for r in cols.get("run_id", [])], dtype=bool)
        cols = {k: np.asarray(v)[keep] for k, v in cols.items()}
        return decode_blocks(cols, [n for n in names if n in types], t0, t1)


BLOCK_MAX_S = 3600.0  # the longest cleaned block (Data cleanse's window)


class Runner:
    """Runs a model on every imported dataset (§10.2). ``step()`` is called again and again: it registers, finds
    datasets in the catalogue (once per real second), declares a new dataset's datastreams, and processes a few
    windows of the run in hand. Its commands are pushed to it (§9.2)."""

    MAX_WINDOWS = 6  # windows per step, so that commands and other models get through between steps

    def __init__(self, model: Model, api: Api):
        self.model, self.api = model, api
        self.phase = "starting"
        self.detail = ""
        self.errors = 0
        self.registered = False
        self.subscribed = asyncio.Event()
        self.sub_task = None
        self.handling = 0
        self.scan_s = 1.0  # how often the catalogue is read, in real seconds
        self._scanned = -1e18
        self.datasets: dict = {}  # id -> dataset, in import order
        self.declared: set = set()
        self.planned: set = set()
        self.numbers: dict = {}  # dataset -> the highest run number used
        self.queue: list = []
        self.current: Run | None = None
        self.completed: list = []  # run ids this runner completed, oldest first

    # --- registering and commands ----------------------------------------------------------------------
    async def register(self) -> None:
        api, m = self.api, self.model
        api.quiet = True  # registering: counted, not drawn (§2)
        try:
            api.forget()
            await m.setup(api)
        finally:
            api.quiet = False
        self.registered = True
        # Datastreams and results persist across a restart (D-228); what was in hand is planned again.
        self.declared.clear()
        self.planned.clear()
        if self.current is not None:
            self.queue.insert(0, self.current)  # a run cut short is restarted as a new run (§10.2)
            self.current = None
        self.numbers.clear()  # numbered again from the runs logs, which a Reset instance (FR-50a) empties
        for r in self.queue:
            r.next, r.logged, r.renumber = None, -1, True
        self._scanned = -1e18
        if m.control_key and self.sub_task is None:
            self.sub_task = asyncio.ensure_future(api.subscribe(m.control_key, self._on_command, self._on_open))
            if m.restricted_key:
                self.sub_restricted = asyncio.ensure_future(api.subscribe(m.restricted_key, self._on_command))
        elif not m.control_key:
            self.subscribed.set()

    async def _on_open(self, closed: bool = False) -> None:
        if closed:  # the server went away: register again once it answers, and resubscribe (AT-38)
            self.subscribed.clear()
            self.registered = False
            return
        self.subscribed.set()

    def _new_run(self, ds: dict, settings: dict, restricted: bool = False, start=None, end=None, command=None) -> Run:
        self.numbers[ds["id"]] = self.numbers.get(ds["id"], 0) + 1
        return Run(self.model.id, ds, self.numbers[ds["id"]], settings, restricted, start, end, command)

    async def _on_command(self, cmd: dict) -> None:
        api, m = self.api, self.model
        key = cmd.get("key") or m.control_key
        cmd["restricted"] = key == m.restricted_key
        self.handling += 1
        try:
            try:
                m.validate(api, cmd)
            except Rejected as e:
                await api.command_status(key, cmd["id"], "REJECTED", str(e))
                return
            await api.command_status(key, cmd["id"], "ACCEPTED")
            try:
                req = await m.on_command(api, cmd)
                every = req.get("dataset") is None
                if every:  # a new run over every dataset, newest first (§10.2)
                    targets = list(reversed(list(self.datasets.values())))
                elif req["dataset"] in self.datasets:
                    targets = [self.datasets[req["dataset"]]]
                else:
                    raise Rejected(f"dataset {req['dataset']} has not been imported")
                runs = []
                for ds in targets:
                    if every:  # a settings run not yet started gives way to the new one
                        self.queue = [x for x in self.queue if x.ds["id"] != ds["id"] or x.command is not None]
                    runs.append(self._new_run(ds, req["settings"], req.get("restricted", False), req.get("start"),
                                              req.get("end"), cmd["id"]))
                self.queue[0:0] = runs
                await api.command_status(key, cmd["id"], "COMPLETED",
                                         f"new run{'s' if len(runs) != 1 else ''}: {', '.join(r.id for r in runs) or 'none'}")
            except Rejected as e:
                await api.command_status(key, cmd["id"], "REJECTED", str(e))
            except (Unavailable, Refused):
                raise
            except Exception as e:  # noqa: BLE001 - reported as the command's status
                await api.command_status(key, cmd["id"], "FAILED", f"{type(e).__name__}: {e}")
        except (Unavailable, Refused) as e:
            self.detail = f"a command's status was not reported: {e}"
        finally:
            self.handling -= 1

    # --- datasets and runs ---------------------------------------------------------------------------------
    async def _log(self, run: Run, status: str) -> None:
        """Append to the run's log (FR-35b): ``processing`` at its start and every 10 %, ``complete`` at its end."""
        m = self.model
        rec = {**m.entry(run), "t": self.api.real(), "run_id": run.id, "status": status,
               "done_until": run.done_until, "pct": 100 if status == "complete" else run.pct}
        if status == "complete":
            rec.update(run.result)
        # A runs-log entry is drawn, though processing is not (D-321): the model's progress, a dozen per run.
        quiet, self.api.quiet = self.api.quiet, False
        try:
            await self.api.publish(m.runs_key(run.ds["id"], run.restricted), rec)
        finally:
            self.api.quiet = quiet

    async def _entries(self, ds_id: str) -> list:
        """Every entry of this model's runs logs on a dataset (the restricted one too, when it has one)."""
        m = self.model
        out = []
        for restricted in ((False, True) if m.restricted is not None and m.restricted_runs else (False,)):
            try:
                out += await self.api.all(m.runs_key(ds_id, restricted))
            except NotFound:
                pass
        return out

    async def _plan(self, ds: dict) -> None:
        """A dataset just declared: the runs it needs. Run numbers carry on from its runs logs."""
        entries = await self._entries(ds["id"])
        self.numbers[ds["id"]] = max([self.numbers.get(ds["id"], 0)] + [run_number(e.get("run_id")) for e in entries])
        for r in self.queue:
            if r.ds["id"] == ds["id"] and r.renumber:
                self.numbers[ds["id"]] += 1
                r.renumber, r.n = False, self.numbers[ds["id"]]
                r.id = f"{self.model.id}-{ds['id']}-{r.n}"
        if any(r.ds["id"] == ds["id"] for r in self.queue) or (self.current and self.current.ds["id"] == ds["id"]):
            return  # already wanted
        last: dict = {}
        for e in entries:
            last[e.get("run_id")] = e
        complete = [e for e in last.values() if e.get("status") == "complete"]
        settings = self.model.wanted(ds, complete)
        if settings is not None:
            self.queue.append(self._new_run(ds, settings))

    async def scan(self) -> None:
        """Read the catalogue (§10.2): declare each new dataset, then plan its runs."""
        found = await self.api.datasets()
        self.datasets = {ds["id"]: self.datasets.get(ds["id"], ds) for ds in found}
        # A dataset no longer in the catalogue (after Reset instance) is not processed any further.
        self.queue = [r for r in self.queue if r.ds["id"] in self.datasets]
        if self.current is not None and self.current.ds["id"] not in self.datasets:
            self.current = None
        self.declared &= set(self.datasets)
        self.planned &= set(self.datasets)
        for ds in found:
            if ds["id"] not in self.declared:
                if not await self.model.declare(self.api, ds):
                    self.detail = f"waiting for the inputs of {ds['id']}"
                    continue
                self.declared.add(ds["id"])
            if ds["id"] not in self.planned:
                await self._plan(ds)
                self.planned.add(ds["id"])

    async def _take(self) -> Run | None:
        """The next run whose inputs are ready, oldest wanted first."""
        m = self.model
        for r in list(self.queue):
            if r.ds["id"] not in self.declared or r.renumber:
                continue
            if m.reads_cleanse:
                src = await m.cleanse_run(self.api, r.ds["id"])
                if src is None:
                    self.detail = f"waiting for Data cleanse on {r.ds['id']}"
                    continue
                r.source = src
            self.queue.remove(r)
            return r
        return None

    async def _work(self) -> None:
        """A few windows of the run in hand, oldest first; the last, partial window at the dataset's end."""
        api, m = self.api, self.model
        if self.current is None:
            self.current = await self._take()
            if self.current is None:
                return
        run = self.current
        ds = run.ds
        width = m.window or (run.end - run.start)
        if run.next is None:
            # Whole windows aligned to the dataset's start (D-129); a run on part of it starts in its window.
            run.next = ds["start"] + np.floor((run.start - ds["start"]) / width) * width if m.window else run.start
            run.state.clear()
            run.result.clear()
            await self._log(run, "processing")
            run.logged = 0
        for _ in range(self.MAX_WINDOWS):
            if run.next >= run.end:
                break
            t0 = float(run.next)
            t1 = float(min(t0 + width, run.end))
            await m.process(api, ds, max(t0, run.start), t1, run)
            run.next = t1
            tenth = run.pct // DECILE
            if tenth > run.logged and run.next < run.end:
                run.logged = tenth
                await self._log(run, "processing")
        self.detail = f"{run.id}: {run.pct}%"
        if run.next >= run.end:
            await m.finish(api, ds, run)
            await self._log(run, "complete")
            self.completed.append(run.id)
            self.current = None
            self.detail = f"{run.id} complete"

    async def step(self) -> None:
        api, m = self.api, self.model
        try:
            if not self.registered:
                self.phase, self.detail = "starting", "registering"
                await self.register()
            if m.control_key and not self.subscribed.is_set():
                self.phase, self.detail = "subscribing", "subscribing to its commands"
                return  # ready only once its subscription is open (AT-38)
            api.quiet = True  # processing a dataset is counted, not drawn (D-283), but for its runs entries and calls (D-321)
            now = float(api._real())
            if now - self._scanned >= self.scan_s:
                self._scanned = now
                await self.scan()
            await self._work()
            if self.current is None and not self.queue:
                self.phase = "live"
                self.detail = "every dataset processed" if self.datasets else "no dataset imported yet"
            else:
                self.phase = "processing"
        except NotReady as e:
            self.phase, self.detail = "waiting", str(e)
        except Unavailable as e:
            # The server did not answer: it may have restarted. Register again once it answers.
            self.registered = False
            self.phase, self.detail = "waiting", str(e)
        except Refused as e:
            self.errors += 1
            self.phase, self.detail = "waiting", f"refused: {e}"
        finally:
            api.quiet = False

    async def tick(self, playing: bool = False) -> None:
        """A step, under the name the hosts call it: models follow no clock (4.7)."""
        await self.step()
