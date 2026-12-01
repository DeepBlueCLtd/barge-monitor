"""The data server's HTTP interface: a stand-in that behaves as a configured FROST-Server (FR-06c, §9).

An ordinary ASGI application on FastAPI: it runs unchanged under uvicorn and in Pyodide (NFR-03).
It serves the subset of the **OGC SensorThings API 1.1** (Parts 1 and 2: Sensing and Tasking) that
this system uses, with FROST-Server's MultiDatastream and Projects extensions, and behaves as a
configured FROST-Server 2.8 does wherever this system relies on it (docs/sta-subset.md,
docs/v4-interfaces.md §9.1):

* entity sets under ``/v1.1``: Things, Projects, Datastreams, MultiDatastreams, Sensors,
  ObservedProperties, FeaturesOfInterest, Observations (under their (Multi)Datastream),
  TaskingCapabilities, Actuators, Tasks, and ``CreateObservations``;
* integer identifiers; ``POST`` always creates (``201`` with a ``Location``): a client looks up by
  ``properties/uid`` or ``properties/outputName`` before it creates;
* the query options this system uses: ``$top`` (at most ``MAX_TOP``, a larger one served capped),
  ``$skip``, ``$count``, ``$orderby``, ``$expand`` of navigation properties, ``$select`` with
  ``$resultFormat=dataArray``, and ``$filter`` comparisons joined by ``and`` (docs/sta-subset.md
  names the forms); anything else is refused with ``400``, naming what is offered;
* a missing value is JSON ``null``; ``@iot.nextLink`` while more remain;
* ``PUT``, ``PATCH`` and ``DELETE`` answer ``403``: no account holds an update or delete role (D-224);
* errors are FROST's JSON ``{"code", "type": "error", "message"}``; ``401`` and ``403`` from the
  authentication filter are HTML pages, as Tomcat's are; no client relies on a body;
* no ``503``: while starting or down the server answers nothing (``ServerUnavailable``; the relay
  reports a network failure).

**MQTT** (§9.2). FROST publishes every created entity on topics such as
``v1.1/TaskingCapabilities(5)/Tasks``. The browser cannot open MQTT itself through the relay, so the
stand-in serves the same topics over HTTP: ``GET /mqtt?topic=<topic>`` is a never-ending NDJSON
stream of the entities published on that topic, one per line, each only to a subscriber who may read
it (FROST's ``auth.mqtt.fineGrainedAuth``). This is the stand-in's only path that FROST does not have.

**Authentication and Projects** are the server's own (§9.3; ``accounts.py``). Every request needs
``Authorization: Basic``; without valid credentials ``401`` with ``WWW-Authenticate``, as FROST sends
it (the relay drops the header, D-226). A Thing the account may not read is **absent**: not listed,
``404`` when named (FR-93), and so is everything under it: its datastreams, their observations, its
tasking capabilities and their tasks.

The CSV importer (``importer.py``) is a module of this server: its datasets are stored
MultiDatastreams under the sensors and the CO₂ analysers. The declared profile (FR-41) is the
``properties/profile`` of the Thing ``urn:x-barge:profile``: a stock FROST serves nothing beside its API. One thing here is scaffolding and says so: ``/demonstrator/referee`` (FR-37).
"""
from __future__ import annotations

import asyncio
import html
import json
import math
import re
from urllib.parse import quote, unquote

import numpy as np
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import accounts as A
from . import scoring
from .server import PROFILE_UID, SOSA, iso, iso_many, iso_real, parse_iso
from .store import URN, Subscription, log_output
from .tap import COMPONENTS

V = "/v1.1"
OM = "http://www.opengis.net/def/observationType/OGC-OM/2.0/"
COMPLEX = OM + "OM_ComplexObservation"
OM_OBS = OM + "OM_Observation"
OBS_TYPE = {"Quantity": OM + "OM_Measurement", "Count": OM + "OM_CountObservation",
            "Category": OM + "OM_CategoryObservation", "Boolean": OM + "OM_TruthObservation",
            "Text": OM_OBS, "Time": OM_OBS}
TYPE_OF = {OM + "OM_Measurement": "Quantity", OM + "OM_CountObservation": "Count",
           OM + "OM_CategoryObservation": "Category", OM + "OM_TruthObservation": "Boolean", OM_OBS: "Text"}
FIELD_TYPES = ("Quantity", "Count", "Category", "Boolean", "Text", "Time")
CONFORMANCE = [
    "http://www.opengis.net/spec/iot_sensing/1.1/req/datamodel",
    "http://www.opengis.net/spec/iot_sensing/1.1/req/resource-path/resource-path-to-entities",
    "http://www.opengis.net/spec/iot_sensing/1.1/req/request-data",
    "http://www.opengis.net/spec/iot_sensing/1.1/req/create-update-delete",
    "http://www.opengis.net/spec/iot_sensing/1.1/req/data-array/data-array",
    "http://www.opengis.net/spec/iot_sensing/1.1/req/multi-datastream",
    "http://www.opengis.net/spec/iot_sensing/1.1/req/create-observations-via-mqtt/observations-creation",
    "http://www.opengis.net/spec/iot_tasking/1.0/req/tasking-core",
    "https://fraunhoferiosb.github.io/FROST-Server/extensions/DataModel-Projects.html",
]
ENTITY_SETS = ("Things", "Projects", "Locations", "HistoricalLocations", "Datastreams", "MultiDatastreams", "Sensors",
               "ObservedProperties", "FeaturesOfInterest", "Observations", "Actuators", "TaskingCapabilities", "Tasks")
REASONS = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
           409: "Conflict", 415: "Unsupported Media Type", 500: "Internal Server Error"}
REFEREE = "/demonstrator/referee"
MQTT = "/mqtt"
NDJSON = "application/x-ndjson"
DEFAULT_TOP = 100  # FROST's defaultTop
MAX_TOP = 50_000  # the deployment's maxTop (deploy/frost); a larger $top is served capped, as FROST serves it
SHOWN_BYTES = 4 * 4000  # what a captured message shows of a body (the tap clips it further)
PRECISION = 2
MQTT_TOPIC = re.compile(r"^v1\.1/(?:(TaskingCapabilities|Datastreams|MultiDatastreams)\((\d+)\)/)?"
                        r"(Tasks|Observations)$")


class ServerUnavailable(Exception):
    """The server is starting or down: no answer at all (the relay reports a network failure)."""


class Refusal(Exception):
    def __init__(self, status: int, description: str, headers=None):
        super().__init__(description)
        self.status, self.description, self.headers = status, description, headers or {}


def refusal_page(status: int, description: str, headers=None) -> Response:
    """FROST's refusals: JSON from the application; HTML from the authentication filter (401, 403), as Tomcat's
    pages are. No client may rely on a body (§9.1)."""
    if status in (401, 403):
        title = f"HTTP Status {status} – {REASONS.get(status, 'Error')}"
        body = (f"<!doctype html><html lang=\"en\"><head><title>{title}</title></head><body><h1>{title}</h1>"
                f"<p>{html.escape(description)}</p></body></html>")
        return Response(body, status_code=status, media_type="text/html", headers=headers or {})
    return JSONResponse({"code": status, "type": "error", "message": description}, status_code=status,
                        headers=headers or {})


def letter_for_request(method: str, path: str) -> str:
    path = path.rstrip("/")
    if path.startswith(REFEREE):
        return "I"
    if method == "POST" and path.endswith("/Tasks"):
        return "K"
    if method == "POST" and (path.endswith("/Observations") or path.endswith("/CreateObservations")):
        return "O"
    return "Q"


def letter_for_response(status: int, path: str, query: str = "") -> str:
    path = path.rstrip("/")
    if status >= 400:
        return "H"
    if path.startswith(REFEREE):
        return "I"
    if PROFILE_UID in unquote(query):
        return "P"
    if path.endswith("/Observations"):
        return "O"
    return "D"


def _shown(b: bytes) -> str:
    if len(b) <= SHOWN_BYTES:
        return b.decode("utf-8", "replace")
    return b[:SHOWN_BYTES].decode("utf-8", "replace") + f"… ({len(b)} bytes in all)"


# --- Projects (§9.3) ------------------------------------------------------------------------------
class Access:
    """What one account may do, worked out on every request from its current role (FR-116)."""

    def __init__(self, store, acct: A.Account):
        self.store, self.acct = store, acct
        self.global_roles = A.global_roles(acct)
        self._roles: dict[int, set] = {}

    def roles(self, pid: int) -> set:
        if pid not in self._roles:
            p = self.store.projects.get(pid)
            self._roles[pid] = A.project_roles(self.acct, p["name"]) if p else set()
        return self._roles[pid]

    def reads_project(self, p: dict) -> bool:
        return "read" in self.global_roles or p["public"] or bool(self.roles(p["id"]))

    def reads(self, thing: dict | None) -> bool:
        """FROST's rule: the global read role, or a public Project, or any role in one of the Thing's Projects. A
        Thing in no Project is read only with the global role."""
        if thing is None:
            return False
        if "read" in self.global_roles:
            return True
        for pid in thing["projects"]:
            p = self.store.projects.get(pid)
            if p is not None and (p["public"] or self.roles(pid)):
                return True
        return False

    def creates_under(self, thing: dict) -> bool:
        return any("create" in self.roles(pid) for pid in thing["projects"])

    def tasks(self, thing: dict) -> bool:
        return any(self.roles(pid) & {"create", "taskcreate"} for pid in thing["projects"])


# --- $filter: the comparisons this system uses (docs/sta-subset.md) -------------------------------------
_TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<time>\d{4}-\d\d-\d\dT[0-9:.]+(?:Z|[+-]\d\d:\d\d))"
                    r"|(?P<num>-?\d+(?:\.\d+)?(?![\w-]))|(?P<word>[A-Za-z_@$][\w@.]*(?:/[A-Za-z_@][\w@.]*)*))")
_OPS = ("eq", "ne", "gt", "ge", "lt", "le")
FILTER_HELP = ("the stand-in's $filter offers comparisons (eq, ne, gt, ge, lt, le) of a property path with a "
               "literal, joined by 'and' (docs/sta-subset.md)")


def parse_filter(text: str | None) -> list[tuple[str, str, object]]:
    """``a/b eq 'x' and t ge 2031-04-07T00:00:00Z`` → [(path, op, value)]."""
    if not text:
        return []
    toks, pos = [], 0
    while pos < len(text):
        if not text[pos:].strip():
            break
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise Refusal(400, f"$filter: cannot read {text[pos:pos + 20]!r}; {FILTER_HELP}")
        kind = m.lastgroup
        raw = m.group(kind)
        if kind == "str":
            toks.append(("lit", raw[1:-1].replace("''", "'")))
        elif kind == "time":
            toks.append(("lit", ("time", raw)))
        elif kind == "num":
            toks.append(("lit", float(raw) if "." in raw else int(raw)))
        elif raw in ("true", "false", "null"):
            toks.append(("lit", {"true": True, "false": False, "null": None}[raw]))
        elif raw in _OPS or raw == "and":
            toks.append(("op", raw))
        else:
            toks.append(("path", raw))
        pos = m.end()
    out = []
    i = 0
    while i < len(toks):
        if len(toks) - i < 3:
            raise Refusal(400, f"$filter: incomplete comparison; {FILTER_HELP}")
        (k1, path), (k2, op), (k3, val) = toks[i:i + 3]
        if k1 != "path" or k2 != "op" or op not in _OPS or k3 != "lit":
            raise Refusal(400, f"$filter: not a comparison; {FILTER_HELP}")
        out.append((path, op, val))
        i += 3
        if i < len(toks):
            if toks[i] != ("op", "and"):
                raise Refusal(400, f"$filter: comparisons are joined by 'and' only; {FILTER_HELP}")
            i += 1
    return out


def _cmp(a, op, b) -> bool:
    if isinstance(b, tuple) and b and b[0] == "time":
        b = parse_iso(b[1])
        if isinstance(a, str):
            try:
                a = parse_iso(a.split("/")[0])
            except ValueError:
                return False
    if op == "eq":
        return a == b
    if op == "ne":
        return a != b
    if a is None or b is None:
        return False
    try:
        return {"gt": a > b, "ge": a >= b, "lt": a < b, "le": a <= b}[op]
    except TypeError:
        return False


def _at(entity: dict, path: str):
    cur = entity
    for part in path.split("/"):
        if part == "id":
            part = "@iot.id"
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def matches(entity: dict, conds) -> bool:
    return all(_cmp(_at(entity, p), op, v) for p, op, v in conds)


# --- resource paths ------------------------------------------------------------------------------------
_SEGMENT = re.compile(r"^([A-Za-z]+)(?:\((\d+|'[^']*')\))?$")


def parse_path(rel: str) -> list[tuple[str, int | None]]:
    parts = [p for p in rel.split("/") if p]
    out = []
    for p in parts:
        m = _SEGMENT.match(p)
        if not m:
            raise Refusal(404, f"Path is not valid: {p}")
        key = m.group(2)
        if key is not None and key.startswith("'"):
            raise Refusal(404, "Not Found")  # ids are integers: a string id names nothing here
        out.append((m.group(1), int(key) if key is not None else None))
    return out


def _uom(f: dict) -> dict:
    code = (f.get("uom") or {}).get("code")
    if f.get("type") == "Quantity" and code:
        return {"name": code, "symbol": code, "definition": f"http://unitsofmeasure.org/ucum.html#para-{code}"}
    return {"name": None, "symbol": None, "definition": None}


def create_app(rt) -> "Gate":
    """The data server's stand-in: under uvicorn or in Pyodide, the same object (NFR-03)."""
    app = FastAPI(
        title="Canal barge weather demonstrator: data server stand-in (FROST-Server)",
        version="4.8.0",
        description=("What this system needs of a SensorThings server (OGC SensorThings API 1.1, Sensing and Tasking, "
                     "with FROST-Server's MultiDatastream and Projects extensions), as a stand-in that behaves as a "
                     "configured FROST-Server does (FR-06c). Every request needs Basic credentials. Everything is "
                     "fictional."),
        openapi_url=None, docs_url=None, redoc_url=None,
    )

    def srv():
        return rt.server

    def store():
        return rt.store

    @app.exception_handler(Refusal)
    async def refusal_handler(_request, exc: Refusal):
        return refusal_page(exc.status, exc.description, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_request, exc: RequestValidationError):
        err = exc.errors()[0] if exc.errors() else {}
        return refusal_page(400, f"{err.get('loc', ['?'])[-1]}: {err.get('msg', 'invalid')}")

    def who(request: Request) -> A.Account:
        return request.state.account  # read on every request (FR-116, D-151)

    def access(request: Request) -> Access:
        a = getattr(request.state, "access", None)
        if a is None:
            a = request.state.access = Access(store(), who(request))
        return a

    def base(request: Request) -> str:
        return str(request.base_url).rstrip("/")

    async def json_body(request: Request):
        raw = await request.body()
        try:
            return json.loads(raw or b"null")
        except json.JSONDecodeError:
            raise Refusal(400, "Could not parse json.")

    # --- entities as served ---------------------------------------------------------------------------------
    def self_link(request, kind, eid):
        return f"{base(request)}{V}/{kind}({eid})"

    def nav(request, kind, eid, *names):
        return {f"{n}@iot.navigationLink": f"{base(request)}{V}/{kind}({eid})/{n}" for n in names}

    def thing_json(request, s, expand=()):
        props = {"uid": s["uid"], "definition": s["feature"], "assetType": s["asset"], **s.get("properties", {})}
        if s["uid"] == PROFILE_UID and not srv().claims_profile():
            # An honest server's configuration declares the profile only while its offering meets it (FR-41); a
            # misconfigured one declares it all the same (D-210). FROST holds what configure.py wrote.
            props.pop("profile", None)
        if s["parent"]:
            props["parent"] = s["parent"]
        out = {"@iot.selfLink": self_link(request, "Things", s["id"]), "@iot.id": s["id"], "name": s["label"],
               "description": s["description"], "properties": props,
               **nav(request, "Things", s["id"], "Locations", "HistoricalLocations", "Datastreams", "MultiDatastreams",
                     "TaskingCapabilities", "Projects")}
        for e in expand:
            if e == "Datastreams":
                out[e] = [ds_json(request, d) for d in streams_of(s["id"], "ds")]
            elif e == "MultiDatastreams":
                out[e] = [ds_json(request, d) for d in streams_of(s["id"], "md")]
            elif e == "TaskingCapabilities":
                out[e] = [tc_json(request, c) for c in caps_of(s["id"])]
            elif e == "Projects":
                out[e] = [project_json(request, store().projects[p]) for p in s["projects"]
                          if p in store().projects and access(request).reads_project(store().projects[p])]
            else:
                raise Refusal(400, f"$expand: {e} is not offered on Things")
        return out

    def project_json(request, p):
        return {"@iot.selfLink": self_link(request, "Projects", p["id"]), "@iot.id": p["id"], "name": p["name"],
                "description": p["description"], "public": p["public"], "properties": {},
                **nav(request, "Projects", p["id"], "Things")}

    def feature_json(request, f):
        return {"@iot.selfLink": self_link(request, "FeaturesOfInterest", f["id"]), "@iot.id": f["id"],
                "name": f["name"], "description": f["description"], "encodingType": "application/geo+json",
                "feature": {"type": "Point", "coordinates": [0, 0]}, "properties": {"uid": f["uid"]}}

    def streams_of(thing_id, kind):
        return [d for d in store().datastreams.values()
                if d["system"] == thing_id and d["kind"] == kind and srv().served(d)]

    def caps_of(thing_id):
        return [c for c in store().controlstreams.values() if c["system"] == thing_id]

    def ds_json(request, d, expand=()):
        rec = srv().visible(d)
        fields = [f for f in rec["fields"] if not (f["type"] == "Time" and f["name"] == "time")]
        span = srv().time_range(d)
        times = f"{iso(span[0])}/{iso(span[1])}" if span else None
        kind = "MultiDatastreams" if d["kind"] == "md" else "Datastreams"
        props = {"outputName": d["outputName"]}
        out = {"@iot.selfLink": self_link(request, kind, d["id"]), "@iot.id": d["id"], "name": d["name"],
               "description": d.get("description") or d["name"]}
        if d["kind"] == "md":
            out.update(observationType=COMPLEX, multiObservationDataTypes=[OBS_TYPE[f["type"]] for f in fields],
                       unitOfMeasurements=[_uom(f) for f in fields])
            props["fields"] = fields
        else:
            out.update(observationType=OM_OBS, unitOfMeasurement=_uom({}))
            props["resultSchema"] = dict(rec, fields=fields)
        out.update(phenomenonTime=times, resultTime=times, properties=props,
                   **nav(request, kind, d["id"], "Thing", "Sensor",
                         "ObservedProperties" if d["kind"] == "md" else "ObservedProperty", "Observations"))
        for e in expand:
            if e == "Thing":
                out["Thing"] = thing_json(request, store().systems[d["system"]])
            elif e in ("ObservedProperties", "ObservedProperty"):
                ops = [op_json(f) for f in fields]
                out[e] = ops if d["kind"] == "md" else ops[:1]
            else:
                raise Refusal(400, f"$expand: {e} is not offered on {kind}")
        return out

    def op_json(f):
        return {"name": f["name"], "definition": f.get("definition", ""), "description": f.get("label", f["name"])}

    def tc_json(request, c, expand=()):
        out = {"@iot.selfLink": self_link(request, "TaskingCapabilities", c["id"]), "@iot.id": c["id"],
               "name": c["name"], "description": c.get("description") or c["name"],
               "taskingParameters": c["schema"], "properties": {"inputName": c["inputName"]},
               **nav(request, "TaskingCapabilities", c["id"], "Thing", "Actuator", "Tasks")}
        for e in expand:
            if e == "Thing":
                out["Thing"] = thing_json(request, store().systems[c["system"]])
            else:
                raise Refusal(400, f"$expand: {e} is not offered on TaskingCapabilities")
        return out

    # --- query options --------------------------------------------------------------------------------------
    def options(request: Request) -> dict:
        q = request.query_params
        allowed = {"$top", "$skip", "$count", "$orderby", "$filter", "$expand", "$select", "$resultFormat"}
        bad = [k for k in q.keys() if k.startswith("$") and k not in allowed]
        if bad:
            raise Refusal(400, f"query option {bad[0]} is not offered by the stand-in (docs/sta-subset.md)")
        try:
            top = int(q.get("$top", DEFAULT_TOP))
            skip = int(q.get("$skip", 0))
        except ValueError:
            raise Refusal(400, "$top and $skip are whole numbers")
        if top < 0 or skip < 0:
            raise Refusal(400, "$top and $skip are zero or more")
        expand = [e.strip() for e in (q.get("$expand") or "").split(",") if e.strip()]
        if any("(" in e or "/" in e for e in expand):
            raise Refusal(400, "$expand: the stand-in expands navigation properties one level, without options")
        orderby = (q.get("$orderby") or "").strip()
        return {"top": min(top, MAX_TOP), "skip": skip, "count": (q.get("$count") or "").lower() == "true",
                "filter": parse_filter(q.get("$filter")), "expand": expand, "orderby": orderby,
                "select": [s.strip() for s in (q.get("$select") or "").split(",") if s.strip()],
                "dataArray": (q.get("$resultFormat") or "") == "dataArray"}

    def next_link(request, o, n_total_after):
        if not n_total_after:
            return None
        params = dict(request.query_params)
        params["$top"] = str(o["top"])
        params["$skip"] = str(o["skip"] + o["top"])
        url = str(request.url).split("?")[0]
        return url + "?" + "&".join(f"{k}={quote(v, safe=',$/:()')}" for k, v in params.items())

    def collection(request, items: list, o: dict, order_keys=None) -> dict:
        items = [x for x in items if matches(x, o["filter"])]
        if o["orderby"]:
            m = re.fullmatch(r"(@?iot\.id|id|name|properties/\w+)(?:\s+(asc|desc))?", o["orderby"])
            if not m:
                raise Refusal(400, f"$orderby {o['orderby']!r} is not offered here")
            key = m.group(1)
            items.sort(key=lambda x: (_at(x, "id" if key in ("id", "@iot.id", "iot.id") else key) is None,
                                      _at(x, "id" if key in ("id", "@iot.id", "iot.id") else key) or 0),
                       reverse=m.group(2) == "desc")
        total = len(items)
        page = items[o["skip"]:o["skip"] + o["top"]]
        out = {}
        if o["count"]:
            out["@iot.count"] = total
        nl = next_link(request, o, total > o["skip"] + o["top"])
        if nl:
            out["@iot.nextLink"] = nl
        out["value"] = page
        return out

    # --- lookups --------------------------------------------------------------------------------------------
    def thing(request, tid) -> dict:
        s = store().systems.get(tid)
        if s is None or not access(request).reads(s):
            raise Refusal(404, "Not Found")  # absent, whether or not it exists (FR-93)
        return s

    def stream(request, kind, did) -> dict:
        d = store().datastreams.get(did)
        if d is None or d["kind"] != kind or not srv().served(d) or not access(request).reads(
                store().systems.get(d["system"])):
            raise Refusal(404, "Not Found")
        return d

    def stream_any(request, kind, did) -> dict:
        """A stream to write to: one with every output switched off still takes its model's observations (FR-52)."""
        d = store().datastreams.get(did)
        if d is None or d["kind"] != kind or not access(request).reads(store().systems.get(d["system"])):
            raise Refusal(404, "Not Found")
        return d

    def cap(request, cid) -> dict:
        c = store().controlstreams.get(cid)
        if c is None or not access(request).reads(store().systems.get(c["system"])):
            raise Refusal(404, "Not Found")
        return c

    def task(request, kid) -> dict:
        k = store().commands.get(kid)
        if k is None:
            raise Refusal(404, "Not Found")
        cap(request, k["controlstream@id"])
        return k

    def ref_id(body, name, required=True):
        v = body.get(name) if isinstance(body, dict) else None
        if v is None:
            if required:
                raise Refusal(400, f"Missing required property '{name}'")
            return None
        if not isinstance(v, dict) or not isinstance(v.get("@iot.id"), int):
            raise Refusal(400, f"{name}: a reference {{\"@iot.id\": n}} to an existing entity is needed here")
        return v["@iot.id"]

    def need(body, *names, entity="entity"):
        for n in names:
            if not isinstance(body, dict) or body.get(n) in (None, ""):
                raise Refusal(400, f"Could not parse json. Missing required property '{entity}/{n}'")

    # --- creating -------------------------------------------------------------------------------------------
    async def create_thing(request, body):
        need(body, "name", "description", entity="Thing")
        props = body.get("properties") if isinstance(body.get("properties"), dict) else {}
        uid = props.get("uid")
        if not isinstance(uid, str) or not uid.startswith(URN):
            raise Refusal(400, "a Thing here carries properties/uid, a urn:x-barge: unique id (§6)")
        pids = []
        for p in body.get("Projects") or []:
            if not isinstance(p, dict) or not isinstance(p.get("@iot.id"), int) or p["@iot.id"] not in store().projects:
                raise Refusal(400, "Projects: references {\"@iot.id\": n} to existing Projects")
            pids.append(p["@iot.id"])
        ac = access(request)
        # FROST's Projects rule: a new Thing names its Projects, and the account creates in each of them.
        if not pids or not all("create" in ac.roles(p) for p in pids):
            raise Refusal(403, "this account may not create a Thing in these Projects")
        parent = props.get("parent")
        if parent is not None and not isinstance(parent, str):
            raise Refusal(400, "properties/parent is the parent's uid")
        extra = {k: v for k, v in props.items() if k not in ("uid", "parent", "definition", "assetType")}
        s = store().create_system(uid, body["name"], body["description"], props.get("definition") or SOSA + "System",
                                  props.get("assetType") or "Process", parent=parent, owner=who(request).user,
                                  projects=pids, properties=extra)
        return created(request, "Things", s["id"])

    def created(request, kind, eid):
        return Response(status_code=201, headers={"Location": self_link(request, kind, eid)})

    def fields_of_md(body) -> list[dict]:
        """The record a MultiDatastream carries: ``properties/fields`` (SWE Common fields, the convention of
        docs/sta-subset.md), checked against its ObservedProperties, data types and units."""
        ops = body.get("ObservedProperties")
        types = body.get("multiObservationDataTypes")
        uoms = body.get("unitOfMeasurements")
        if not isinstance(ops, list) or not isinstance(types, list) or not isinstance(uoms, list) or not ops:
            raise Refusal(400, "a MultiDatastream needs ObservedProperties, multiObservationDataTypes and "
                               "unitOfMeasurements")
        if not (len(ops) == len(types) == len(uoms)):
            raise Refusal(400, "Size of list of unitOfMeasurements (%d) is not equal to size of "
                               "multiObservationDataTypes (%d)" % (len(uoms), len(types)))
        props = body.get("properties") if isinstance(body.get("properties"), dict) else {}
        fields = props.get("fields")
        if fields is None:
            fields = [{"type": TYPE_OF.get(t, "Text"), "name": (o.get("name") if isinstance(o, dict) else None)
                       or f"field{i}", "definition": (o.get("definition") if isinstance(o, dict) else "") or ""}
                      for i, (o, t) in enumerate(zip(ops, types))]
        if not isinstance(fields, list) or len(fields) != len(types):
            raise Refusal(400, "properties/fields names one SWE Common field per ObservedProperty")
        for f, t in zip(fields, types):
            if not isinstance(f, dict) or f.get("type") not in FIELD_TYPES or not f.get("name"):
                raise Refusal(400, f"properties/fields: {f!r} is not a SWE Common field of a supported type")
            if OBS_TYPE[f["type"]] != t:
                raise Refusal(400, f"field {f['name']}: its type {f['type']} is not {t.rsplit('/', 1)[-1]}")
        return fields

    def procedure_projects(request, ent, entity):
        """FROST's Projects rule for a new Sensor or Actuator (made inline): it names Projects, and the account
        creates in each of them. An existing one, named by ``@iot.id``, is taken as it is."""
        if not isinstance(ent, dict) or "@iot.id" in ent:
            return
        pids = [p.get("@iot.id") for p in ent.get("Projects") or [] if isinstance(p, dict)]
        if not pids or not all(p in store().projects and "create" in access(request).roles(p) for p in pids):
            raise Refusal(403, f"a new {entity} names Projects this account creates in")

    async def create_stream(request, kind, body, thing_id=None):
        entity = "MultiDatastream" if kind == "md" else "Datastream"
        need(body, "name", "description", "observationType", entity=entity)
        tid = thing_id if thing_id is not None else ref_id(body, "Thing")
        s = thing(request, tid)
        if body.get("Sensor") is None:
            raise Refusal(400, f"Could not parse json. Missing required property '{entity}/Sensor'")
        props = body.get("properties") if isinstance(body.get("properties"), dict) else {}
        out = props.get("outputName")
        if not isinstance(out, str) or not out:
            raise Refusal(400, "properties/outputName names the stream here (§6)")
        if kind == "md":
            if body["observationType"] != COMPLEX:
                raise Refusal(400, "a MultiDatastream's observationType is OM_ComplexObservation")
            fields = fields_of_md(body)
        else:
            if body.get("ObservedProperty") is None or body.get("unitOfMeasurement") is None:
                raise Refusal(400, "a Datastream needs an ObservedProperty and a unitOfMeasurement")
            rs = props.get("resultSchema")
            if not isinstance(rs, dict) or not isinstance(rs.get("fields"), list) or not rs["fields"]:
                raise Refusal(400, "a Datastream here carries properties/resultSchema, the SWE Common DataRecord of "
                                   "its JSON result (docs/sta-subset.md)")
            fields = rs["fields"]
            for f in fields:
                if not isinstance(f, dict) or f.get("type") not in FIELD_TYPES or not f.get("name"):
                    raise Refusal(400, f"properties/resultSchema: {f!r} is not a supported SWE Common field")
        if not access(request).creates_under(s):
            raise Refusal(403, "this account may not create under this Thing")
        procedure_projects(request, body["Sensor"], "Sensor")
        rec = {"type": "DataRecord", "name": "record", "label": body["name"],
               "fields": [{"type": "Time", "name": "time", "label": "Phenomenon time",
                           "definition": "http://www.opengis.net/def/property/OGC/0/SamplingTime"}] + list(fields)}
        d = store().create_datastream(s["id"], out, body["name"], rec, owner=who(request).user, kind=kind,
                                      description=body["description"])
        return created(request, "MultiDatastreams" if kind == "md" else "Datastreams", d["id"])

    async def create_cap(request, body, thing_id=None):
        need(body, "name", "description", "taskingParameters", entity="TaskingCapability")
        tid = thing_id if thing_id is not None else ref_id(body, "Thing")
        s = thing(request, tid)
        if body.get("Actuator") is None:
            raise Refusal(400, "Could not parse json. Missing required property 'TaskingCapability/Actuator'")
        tp = body["taskingParameters"]
        if not isinstance(tp, dict) or not isinstance(tp.get("fields"), list):
            raise Refusal(400, "taskingParameters is a SWE Common DataRecord")
        props = body.get("properties") if isinstance(body.get("properties"), dict) else {}
        name = props.get("inputName")
        if not isinstance(name, str) or not name:
            raise Refusal(400, "properties/inputName names the capability here (§6)")
        if not access(request).creates_under(s):
            raise Refusal(403, "this account may not create under this Thing")
        procedure_projects(request, body["Actuator"], "Actuator")
        c = store().create_controlstream(s["id"], name, body["name"], tp, owner=who(request).user,
                                         description=body["description"])
        return created(request, "TaskingCapabilities", c["id"])

    async def create_task(request, body, cap_id=None):
        cid = cap_id if cap_id is not None else ref_id(body, "TaskingCapability")
        c = cap(request, cid)
        params = body.get("taskingParameters") if isinstance(body, dict) else None
        if not isinstance(params, dict):
            raise Refusal(400, "Could not parse json. Missing required property 'Task/taskingParameters'")
        if not access(request).tasks(store().systems[c["system"]]):
            raise Refusal(403, "this account may not task this capability")
        kid = store().ids.next("task")
        k = {"id": kid, "controlstream@id": c["id"], "creationTime": iso_real(rt.real()), "parameters": params,
             "sender": who(request).user}
        store().commands[kid] = k
        body_json = task_json(request, k)
        rt.publish(f"v1.1/TaskingCapabilities({c['id']})/Tasks", body_json, thing=store().systems[c["system"]],
                   task=k)
        rt.publish("v1.1/Tasks", body_json, thing=store().systems[c["system"]])
        return created(request, "Tasks", kid)

    def task_json(request, k):
        return {"@iot.selfLink": self_link(request, "Tasks", k["id"]), "@iot.id": k["id"],
                "creationTime": k["creationTime"], "taskingParameters": k["parameters"],
                **nav(request, "Tasks", k["id"], "TaskingCapability")}

    # --- observations ---------------------------------------------------------------------------------------
    def feature_ok(request, body):
        """FROST needs a FeatureOfInterest for an observation, unless its Thing has a Location (none here)."""
        fid = ref_id(body, "FeatureOfInterest", required=False)
        if fid is None or fid not in store().features:
            raise Refusal(400, "an Observation needs its FeatureOfInterest ({\"@iot.id\": n}): the Thing has no "
                               "Location to make one from")

    def decode_result(d, result) -> dict:
        types = [(f["name"], f["type"]) for f in d["schema"]["fields"] if f["name"] != "time"]
        if d["kind"] == "md":
            served = [f["name"] for f in srv().visible(d)["fields"] if f["name"] != "time"]
            if not isinstance(result, list):
                raise Refusal(400, "a MultiDatastream's result is an array, one value per ObservedProperty")
            names = [n for n, _ in types]
            # A stream with outputs switched off takes its full record (FR-52); or the record as served.
            order = names if len(result) == len(names) else served if len(result) == len(served) else None
            if order is None:
                raise Refusal(400, f"the result has {len(result)} values; the MultiDatastream has {len(names)}")
            ty = dict(types)
            return {n: _decode(n, ty[n], v) for n, v in zip(order, result)}
        if not isinstance(result, dict):
            raise Refusal(400, "this Datastream's result is a JSON object (its properties/resultSchema)")
        ty = dict(types)
        row = {}
        for k, v in result.items():
            if k not in ty:
                raise Refusal(400, f"result member {k} is not in the Datastream's properties/resultSchema")
            row[k] = _decode(k, ty[k], v)
        return row

    def observe(request, d, body) -> int:
        if not isinstance(body, dict):
            raise Refusal(400, "Could not parse json: an Observation is one JSON object")
        if not access(request).creates_under(store().systems[d["system"]]):
            raise Refusal(403, "this account may not create observations here")
        t = body.get("phenomenonTime")
        if not isinstance(t, str):
            raise Refusal(400, "Could not parse json. Missing required property 'Observation/phenomenonTime'")
        feature_ok(request, body)
        try:
            tt = parse_iso(t.split("/")[0])
        except ValueError as e:
            raise Refusal(400, f"phenomenonTime: {e}")
        if "result" not in body:
            raise Refusal(400, "Could not parse json. Missing required property 'Observation/result'")
        oid = store().append_row(d, tt, decode_result(d, body["result"]))
        kind = "MultiDatastreams" if d["kind"] == "md" else "Datastreams"
        if rt.hub.subs:  # published on MQTT, as FROST publishes every new observation
            th = store().systems[d["system"]]
            obs = {"@iot.selfLink": self_link(request, "Observations", oid), "@iot.id": oid,
                   "phenomenonTime": iso(tt), "resultTime": iso(tt), "result": body["result"]}
            rt.publish(f"v1.1/{kind}({d['id']})/Observations", obs, thing=th)
            rt.publish("v1.1/Observations", obs, thing=th)
        return oid

    def obs_query(request, d, o):
        """The indices of a stream's observations that a query asks for, in order, and how many match."""
        ser = d["series"]
        n = len(ser)
        t0, t1, lo_open, hi_open = -math.inf, math.inf, False, False
        masks = []
        for path, op, v in o["filter"]:
            if path in ("phenomenonTime", "resultTime"):
                if not (isinstance(v, tuple) and v[0] == "time") or op == "ne":
                    raise Refusal(400, f"$filter on {path}: compare it with an ISO 8601 time; {FILTER_HELP}")
                tv = parse_iso(v[1])
                if op in ("ge", "gt"):
                    if tv > t0 or (tv == t0 and op == "gt"):
                        t0, lo_open = tv, op == "gt"
                elif op in ("le", "lt"):
                    if tv < t1 or (tv == t1 and op == "lt"):
                        t1, hi_open = tv, op == "lt"
                else:
                    t0 = t1 = tv
            elif path.startswith("result/") and d["kind"] == "ds" and op in ("eq", "ne"):
                col = path[len("result/"):]
                if col not in ser.cols:
                    masks.append(np.zeros(n, dtype=bool) if op == "eq" else np.ones(n, dtype=bool))
                    continue
                vals = ser.cols[col]
                want = float(v) if ser.types.get(col) in ("Quantity", "Count", "Boolean") and v is not None else v
                m = np.asarray([x == want for x in vals], dtype=bool) if vals.dtype == object else (vals == want)
                masks.append(m if op == "eq" else ~m)
            else:
                raise Refusal(400, f"$filter on Observations: {path} {op} is not offered; the stand-in offers "
                                   "phenomenonTime and resultTime comparisons and result/<member> eq on a Datastream's "
                                   "JSON result")
        i0, i1 = ser.range(t0, t1)
        idx = np.arange(i0, i1)
        if lo_open or hi_open:
            tt = ser.t[idx]
            keep = np.ones(len(idx), dtype=bool)
            if lo_open:
                keep &= tt > t0
            if hi_open:
                keep &= tt < t1
            idx = idx[keep]
        for m in masks:
            idx = idx[m[idx]]
        ob = o["orderby"]
        if ob:
            m = re.fullmatch(r"(phenomenonTime|resultTime|id|@iot\.id)(?:\s+(asc|desc))?", ob)
            if not m:
                raise Refusal(400, f"$orderby {ob!r} is not offered on Observations; phenomenonTime, resultTime or id")
            if m.group(1) in ("id", "@iot.id"):
                idx = idx[np.argsort(ser.seq[idx], kind="stable")]
            if m.group(2) == "desc":
                idx = idx[::-1]
        return idx

    def obs_values(d, rec, cols, names):
        fields = [x for x in rec["fields"] if x["name"] in names]
        return [(x["name"], _column(x, cols[x["name"]])) for x in fields]

    def observations_response(request, d, o):
        idx_all = obs_query(request, d, o)
        total = len(idx_all)
        idx = idx_all[o["skip"]:o["skip"] + o["top"]]
        rec = srv().visible(d)
        names = [x["name"] for x in rec["fields"] if x["name"] != "time"]
        ser = d["series"]
        cols = ser.take(idx, names)
        times = iso_many(cols["t"]) if len(idx) else []
        ids = ser.seq[idx].tolist()
        values = obs_values(d, rec, cols, names)
        if d["kind"] == "md":
            results = [list(r) for r in zip(*[v for _, v in values])] if values else [[] for _ in ids]
        else:
            keys = [n for n, _ in values]
            results = [{k: x for k, x in zip(keys, r) if x is not None} for r in zip(*[v for _, v in values])] \
                if values else [{} for _ in ids]
        kind = "MultiDatastreams" if d["kind"] == "md" else "Datastreams"
        nl = next_link(request, o, total > o["skip"] + o["top"])
        if o["dataArray"]:
            comps = o["select"] or ["id", "phenomenonTime", "result"]
            bad = [c for c in comps if c not in ("id", "@iot.id", "phenomenonTime", "resultTime", "result")]
            if bad:
                raise Refusal(400, f"$select {bad[0]} is not offered with dataArray")
            src = {"id": ids, "@iot.id": ids, "phenomenonTime": times, "resultTime": times, "result": results}
            arr = [list(r) for r in zip(*[src[c] for c in comps])] if len(ids) else []
            block = {f"{kind[:-1]}@iot.navigationLink": self_link(request, kind, d["id"]), "components": comps}
            if o["count"]:
                block["dataArray@iot.count"] = len(arr)
            block["dataArray"] = arr
            out = {}
            if o["count"]:
                out["@iot.count"] = total
            if nl:
                out["@iot.nextLink"] = nl
            out["value"] = [block] if arr else []
            return JSONResponse(out)
        items = [{"@iot.selfLink": self_link(request, "Observations", i), "@iot.id": i, "phenomenonTime": tt,
                  "resultTime": tt, "result": r} for i, tt, r in zip(ids, times, results)]
        out = {}
        if o["count"]:
            out["@iot.count"] = total
        if nl:
            out["@iot.nextLink"] = nl
        out["value"] = items
        return JSONResponse(out, headers={"content-type": "application/json"})

    async def create_observations(request, body):
        """FROST's CreateObservations: many observations in one POST, as a dataArray per (Multi)Datastream. Answers
        ``201`` with one selfLink (or ``"error"``) per row."""
        if not isinstance(body, list):
            raise Refusal(400, "CreateObservations takes a JSON array of dataArray blocks")
        out = []
        for block in body:
            if not isinstance(block, dict):
                raise Refusal(400, "a dataArray block is a JSON object")
            if "MultiDatastream" in block:
                d = stream_any(request, "md", ref_id(block, "MultiDatastream"))
            else:
                d = stream_any(request, "ds", ref_id(block, "Datastream"))
            comps = block.get("components")
            rows = block.get("dataArray")
            if not isinstance(comps, list) or not isinstance(rows, list):
                raise Refusal(400, "a dataArray block has components and dataArray")
            for r in rows:
                if not isinstance(r, list) or len(r) != len(comps):
                    out.append("error")
                    continue
                ob = dict(zip(comps, r))
                if "FeatureOfInterest/id" in ob:
                    ob["FeatureOfInterest"] = {"@iot.id": ob.pop("FeatureOfInterest/id")}
                try:
                    oid = observe(request, d, ob)
                    out.append(self_link(request, "Observations", oid))
                except Refusal as e:
                    if e.status == 403:
                        raise
                    out.append("error")
        return JSONResponse(out, status_code=201)

    # --- the one route: SensorThings resource paths ------------------------------------------------------
    @app.post(REFEREE + "/{kind}", summary="Score a result against the manifest (demonstrator scaffolding)")
    async def referee(request: Request, kind: str):
        """Scored here, outside the model: a model never sees the manifest or the position (FR-37)."""
        payload = await json_body(request)
        try:
            return scoring.referee(kind, payload)
        except (KeyError, TypeError, ValueError) as e:  # KeyError first: it is a LookupError too
            raise Refusal(400, f"referee: {e}")
        except LookupError as e:
            raise Refusal(404, str(e))

    @app.get(MQTT, summary="The stand-in's MQTT topics over HTTP: an NDJSON stream of what is published (§9.2)")
    async def mqtt(request: Request):
        topic = request.query_params.get("topic") or ""
        if not MQTT_TOPIC.match(topic):
            raise Refusal(400, "topic: v1.1/TaskingCapabilities(<id>)/Tasks, v1.1/(Multi)Datastreams(<id>)/"
                               "Observations, v1.1/Tasks or v1.1/Observations")
        s = request.state
        sub = rt.hub.subscribe(Subscription(topic, s.account, s.model))  # registered before the answer

        async def lines():
            try:
                while True:
                    msg = await sub.queue.get()
                    if msg is None:
                        return
                    await rt.wait_released()  # held (D-362): the message waits in the server
                    yield (json.dumps(msg, separators=(",", ":")) + "\n").encode()
            finally:
                rt.hub.unsubscribe(sub)
        return StreamingResponse(lines(), media_type=NDJSON, headers={"cache-control": "no-store"})

    @app.api_route("/{rest:path}", methods=["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def sta(request: Request, rest: str):
        method = request.method
        rel = "/" + rest
        if method in ("PUT", "PATCH", "DELETE"):  # no account holds an update or delete role (D-224)
            raise Refusal(403, f"{method} is not allowed for this account: nothing is replaced or deleted")
        if not (rel == V or rel.startswith(V + "/")):
            raise Refusal(404, f"Not Found: /{rest}")
        segs = parse_path(rel[len(V):])
        if not segs:
            if method != "GET":
                raise Refusal(405, f"{method} is not allowed here")
            return {"value": [{"name": n, "url": f"{base(request)}{V}/{n}"} for n in ENTITY_SETS],
                    "serverSettings": {"conformance": CONFORMANCE}}
        if method == "POST":
            return await post(request, segs)
        if method != "GET":
            raise Refusal(405, f"{method} is not allowed here")
        return get(request, segs)

    def get(request, segs):
        o = options(request)
        name, key = segs[0]
        if len(segs) > 2:
            raise Refusal(404, "Path is not valid: the stand-in serves at most one navigation step")
        nav_to = segs[1][0] if len(segs) == 2 else None
        if len(segs) == 2 and segs[1][1] is not None:
            raise Refusal(404, "Path is not valid")
        ac = access(request)
        if name == "Things":
            if key is None:
                if nav_to:
                    raise Refusal(404, "Path is not valid")
                return collection(request, [thing_json(request, s, o["expand"]) for s in store().systems.values()
                                            if ac.reads(s)], o)
            s = thing(request, key)
            if nav_to is None:
                return thing_json(request, s, o["expand"])
            if nav_to == "Datastreams":
                return collection(request, [ds_json(request, d, o["expand"]) for d in streams_of(s["id"], "ds")], o)
            if nav_to == "MultiDatastreams":
                return collection(request, [ds_json(request, d, o["expand"]) for d in streams_of(s["id"], "md")], o)
            if nav_to == "TaskingCapabilities":
                return collection(request, [tc_json(request, c, o["expand"]) for c in caps_of(s["id"])], o)
            if nav_to == "Projects":
                return collection(request, [project_json(request, store().projects[p]) for p in s["projects"]
                                            if p in store().projects and ac.reads_project(store().projects[p])], o)
            if nav_to in ("Locations", "HistoricalLocations"):
                return collection(request, [], o)
            raise Refusal(404, "Path is not valid")
        if name in ("Datastreams", "MultiDatastreams"):
            kind = "md" if name == "MultiDatastreams" else "ds"
            if key is None:
                if nav_to:
                    raise Refusal(404, "Path is not valid")
                return collection(request, [ds_json(request, d, o["expand"]) for d in store().datastreams.values()
                                            if d["kind"] == kind and srv().served(d)
                                            and ac.reads(store().systems.get(d["system"]))], o)
            d = stream(request, kind, key)
            if nav_to is None:
                return ds_json(request, d, o["expand"])
            if nav_to == "Observations":
                return observations_response(request, d, o)
            if nav_to == "Thing":
                return thing_json(request, store().systems[d["system"]], o["expand"])
            if nav_to in ("ObservedProperties", "ObservedProperty"):
                fields = [f for f in srv().visible(d)["fields"] if f["name"] != "time"]
                ops = [op_json(f) for f in fields]
                return collection(request, ops, o) if nav_to == "ObservedProperties" else ops[0]
            raise Refusal(404, "Path is not valid")
        if name == "TaskingCapabilities":
            if key is None:
                if nav_to:
                    raise Refusal(404, "Path is not valid")
                return collection(request, [tc_json(request, c, o["expand"]) for c in store().controlstreams.values()
                                            if ac.reads(store().systems.get(c["system"]))], o)
            c = cap(request, key)
            if nav_to is None:
                return tc_json(request, c, o["expand"])
            if nav_to == "Tasks":
                return collection(request, [task_json(request, k) for k in store().commands.values()
                                            if k["controlstream@id"] == c["id"]], o)
            if nav_to == "Thing":
                return thing_json(request, store().systems[c["system"]], o["expand"])
            raise Refusal(404, "Path is not valid")
        if name == "Tasks":
            if key is None:
                if nav_to:
                    raise Refusal(404, "Path is not valid")
                return collection(request, [task_json(request, k) for k in store().commands.values()
                                            if ac.reads(store().systems.get(
                                                store().controlstreams.get(k["controlstream@id"], {}).get("system")))],
                                  o)
            k = task(request, key)
            if nav_to is None:
                return task_json(request, k)
            if nav_to == "TaskingCapability":
                return tc_json(request, store().controlstreams[k["controlstream@id"]])
            raise Refusal(404, "Path is not valid")
        if name == "Projects":
            ps = [p for p in store().projects.values() if ac.reads_project(p)]
            if key is None:
                return collection(request, [project_json(request, p) for p in ps], o)
            p = next((p for p in ps if p["id"] == key), None)
            if p is None:
                raise Refusal(404, "Not Found")
            if nav_to is None:
                return project_json(request, p)
            if nav_to == "Things":
                return collection(request, [thing_json(request, s) for s in store().systems.values()
                                            if p["id"] in s["projects"] and ac.reads(s)], o)
            raise Refusal(404, "Path is not valid")
        if name == "FeaturesOfInterest":
            fs = [f for f in store().features.values()
                  if "read" in ac.global_roles or any(ac.reads_project(store().projects[p]) for p in f["projects"])]
            if key is None:
                return collection(request, [feature_json(request, f) for f in fs], o)
            f = next((f for f in fs if f["id"] == key), None)
            if f is None:
                raise Refusal(404, "Not Found")
            return feature_json(request, f)
        if name in ENTITY_SETS:
            if key is None:
                return collection(request, [], o)  # served, and empty: this system keeps nothing there itself
            raise Refusal(404, "Not Found")
        raise Refusal(404, f"Path is not valid: {name}")

    async def post(request, segs):
        body = await json_body(request)
        name, key = segs[0]
        if len(segs) == 1 and key is None:
            if name == "Things":
                return await create_thing(request, body)
            if name == "Datastreams":
                return await create_stream(request, "ds", body)
            if name == "MultiDatastreams":
                return await create_stream(request, "md", body)
            if name == "TaskingCapabilities":
                return await create_cap(request, body)
            if name == "Tasks":
                return await create_task(request, body)
            if name == "CreateObservations":
                return await create_observations(request, body)
            if name == "Observations":
                if isinstance(body, dict) and "MultiDatastream" in body:
                    d = stream_any(request, "md", ref_id(body, "MultiDatastream"))
                else:
                    d = stream_any(request, "ds", ref_id(body, "Datastream"))
                return created(request, "Observations", observe(request, d, body))
            raise Refusal(405 if name in ENTITY_SETS else 404,
                          f"the stand-in does not create {name}: clients create them inline")
        if len(segs) == 2 and key is not None and segs[1][1] is None:
            to = segs[1][0]
            if name == "Things" and to in ("Datastreams", "MultiDatastreams"):
                return await create_stream(request, "md" if to == "MultiDatastreams" else "ds", body, key)
            if name == "Things" and to == "TaskingCapabilities":
                return await create_cap(request, body, key)
            if name in ("Datastreams", "MultiDatastreams") and to == "Observations":
                d = stream_any(request, "md" if name == "MultiDatastreams" else "ds", key)
                return created(request, "Observations", observe(request, d, body))
            if name == "TaskingCapabilities" and to == "Tasks":
                return await create_task(request, body, key)
        raise Refusal(405, "POST is not allowed here")

    rt.entity_json = {"task": task_json}
    return Gate(app, rt)


class Gate:
    """The server's front: lifecycle (no answer while starting or down), authentication, capture. A pure ASGI
    middleware around the FastAPI application, so that an MQTT topic streams through it. Nothing is decided by the
    capture headers (§2)."""

    def __init__(self, app: FastAPI, rt):
        self.app = app
        self.rt = rt

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        rt = self.rt
        if not rt.running:
            raise ServerUnavailable()
        tap = rt.tap
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        root = scope.get("root_path", "") or ""
        path = scope["path"]
        rel = (path[len(root):] if root and path.startswith(root) else path) or "/"
        scope = dict(scope, root_path=root, path=root + rel)
        query = scope.get("query_string", b"").decode("latin-1")
        method = scope["method"]
        body = b""
        while True:
            m = await receive()
            if m["type"] == "http.request":
                body += m.get("body", b"")
                if not m.get("more_body"):
                    break
            else:
                break
        auth = headers.get("authorization")
        acct = rt.accounts.authenticate(auth)
        model = headers.get("x-tap-model") or None
        quiet = headers.get("x-tap-quiet") == "1"
        who = "models" if model else (acct.component if acct and acct.component in COMPONENTS else "client")
        hop = headers.get("x-tap-hop", "1")
        token = tap.begin_chain(headers.get("x-tap-chain"), int(hop) if hop.isdigit() else 1)
        ask = f"{method} {rel}{'?' + query if query else ''}"
        shown = None if quiet else ask + (f"\nAuthorization: {auth}" if auth else "") + ("\n\n" + _shown(body) if body else "")
        tap.emit(who, "server", letter_for_request(method, rel), f"{model}: {ask}" if model else ask, shown,
                 model=model, quiet=quiet)
        chain_id = tap.chain_id()
        state = {"start": None, "body": [], "streamed": False}

        async def respond(status: int, out_headers: list, payload: bytes, streamed=False):
            nonlocal token
            hops = tap.end_chain(token)
            out_headers = [h for h in out_headers if h[0].lower() != b"content-length"]
            if not streamed:
                out_headers.append((b"content-length", str(len(payload)).encode()))
            out_headers.append((b"x-tap-hops", str(hops + 1).encode()))
            t2 = tap.begin_chain(chain_id, hops)
            summary = f"{status} {rel}" + (" (subscribed)" if streamed else "")
            tap.emit("server", who, letter_for_response(status, rel, query), f"{model}: {summary}" if model else summary,
                     None if quiet else "MQTT topic open: messages follow as they are published" if streamed
                     else _shown(payload), model=model, quiet=quiet)
            tap.end_chain(t2)
            token = tap.begin_chain(chain_id, hops + 2)
            await send({"type": "http.response.start", "status": status, "headers": out_headers})

        async def refuse(r: Response):
            await respond(r.status_code, list(r.raw_headers), r.body)
            await send({"type": "http.response.body", "body": r.body})

        try:
            if acct is None:  # as FROST's filter answers; the relay drops WWW-Authenticate (D-226)
                return await refuse(refusal_page(401, "valid credentials are needed",
                                                 {"WWW-Authenticate": 'Basic realm="FROST-Server"'}))
            inner = dict(scope)
            inner["state"] = {"account": acct, "model": model, "quiet": quiet}
            delivered = False

            async def inner_receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                while True:  # a streamed answer listens for the client's disconnect
                    m = await receive()
                    if m["type"] == "http.disconnect":
                        return m

            async def inner_send(msg):
                if msg["type"] == "http.response.start":
                    hs = list(msg.get("headers", []))
                    ctype = next((v.decode() for k, v in hs if k.lower() == b"content-type"), "")
                    if ctype.startswith(NDJSON):
                        state["streamed"] = True
                        await respond(msg["status"], hs, b"", streamed=True)
                    else:
                        state["start"] = (msg["status"], hs)
                elif msg["type"] == "http.response.body":
                    if state["streamed"]:
                        await send(msg)
                        return
                    state["body"].append(msg.get("body", b""))
                    if not msg.get("more_body"):
                        payload = b"".join(state["body"])
                        st, hs = state["start"]
                        await respond(st, hs, payload)
                        await send({"type": "http.response.body", "body": payload})

            await self.app(inner, inner_receive, inner_send)
        finally:
            tap.end_chain(token)


# --- module helpers -----------------------------------------------------------------------------

def _decode(name: str, ty: str, v):
    """One published value, as stored: numbers as float (NaN missing), times as simulated seconds. A missing value
    is JSON null (SensorThings)."""
    if v is None:
        return np.nan if ty in ("Quantity", "Count", "Boolean", "Time") else None
    if ty == "Quantity":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise Refusal(400, f"{name}: a Quantity is a number or null, not {json.dumps(v)}")
        return float(v)
    if ty == "Count":
        if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
            raise Refusal(400, f"{name}: a Count is a whole number or null")
        return float(v)
    if ty == "Boolean":
        if not isinstance(v, bool):
            raise Refusal(400, f"{name}: a Boolean is true, false or null")
        return 1.0 if v else 0.0
    if ty == "Time":
        if v == "":
            return np.nan
        try:
            return parse_iso(v)
        except (ValueError, TypeError, AttributeError):
            raise Refusal(400, f"{name}: not an ISO 8601 time")
    if not isinstance(v, str):
        raise Refusal(400, f"{name}: a {ty} is text")
    return v


def _column(fd: dict, v) -> list:
    ty = fd["type"]
    v = np.asarray(v)
    if ty == "Quantity":
        f = np.round(v.astype(float), PRECISION)
        out = f.tolist()
        return [None if x != x else x for x in out] if np.isnan(f).any() else out
    if ty == "Count":
        return [None if x != x else int(x) for x in v.astype(float).tolist()]
    if ty == "Boolean":
        return [None if x != x else bool(x) for x in v.astype(float).tolist()]
    if ty == "Time":
        f = v.astype(float)
        out = [None] * len(f)
        ok = np.isfinite(f)
        for i, s in zip(np.flatnonzero(ok).tolist(), iso_many(f[ok])):
            out[i] = s
        return out
    return [None if (isinstance(x, float) and x != x) else x for x in v.tolist()]
