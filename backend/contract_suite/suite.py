"""The contract suite for the seam (PR-04, AT-02, AT-24, AT-32): server-neutral, SensorThings.

Written against a minimal async client, so the *same* tests run against the CPython application
under uvicorn, against the JavaScript stand-in in Node, in Pyodide behind the relay, and against a
configured FROST-Server (``deploy/frost``; AT-32). It never relies on a server's identifiers: it finds
everything by ``properties/uid`` and ``properties/outputName``, as the display client does, and it
carries credentials (§9.3).

A client provides:

* ``async request(method, path, params=None, body=None, headers=None)`` returning ``(status, headers,
  body)``, where body is ``read_body(content)``: parsed JSON whenever the body is JSON, and text
  otherwise; paths are relative to the server's root (``v1.1/Things``);
* ``async open_topic(topic, headers=None)`` returning an object with ``status``,
  ``async next_line(timeout)`` (one published entity as a JSON line, or None) and ``async close()``: an
  MQTT subscription (§9.2), over the stand-in's ``/mqtt`` or over MQTT itself.

Tests are in two groups. ``NEED``: what this system needs of any server, FROST-Server included.
``STANDIN``: what the stand-ins also do, to stay faithful to FROST and say what they leave out (§9.1).
"""
from __future__ import annotations

import asyncio
import base64
import json
import traceback
from pathlib import Path

NEED, STANDIN = [], []
URN = "urn:x-barge:"
V = "v1.1"
DEF = "https://deepbluecltd.github.io/barge-monitor/def/"
OM = "http://www.opengis.net/def/observationType/OGC-OM/2.0/"
FEATURE = URN + "feature:barge"
DEMO = {"owner": "demo-owner", "friend": "demo-friend", "analyst": "demo-analyst", "svc-importer": "svc-demo",
        "svc-new-model-2": "svc-demo"}  # labelled demo credentials (PR-07)


def need(fn):
    NEED.append(fn)
    return fn


def standin(fn):
    STANDIN.append(fn)
    return fn


class Skip(Exception):
    pass


def read_body(content: bytes):
    """A response body as JSON whenever it is JSON; else text."""
    text = content.decode("utf-8", errors="replace")
    if text.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(text)
        except ValueError:
            pass
    return text


def contracts_dir() -> Path:
    here = Path(__file__).resolve().parent
    for cand in (here.parent / "contracts", here.parent.parent / "contracts"):
        if cand.is_dir():
            return cand
    raise FileNotFoundError("contracts")


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def location(headers: dict) -> str:
    return {k.lower(): v for k, v in headers.items()}["location"]


def entity_id(href: str) -> int:
    href = href.rstrip("/")
    return int(href[href.rindex("(") + 1:-1])


def q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def log_output(output: str) -> bool:
    return output in ("catalogue", "status", "data-of-interest") or output.startswith("runs__")


class Ctx:
    def __init__(self, client, accounts=None):
        self.c = client
        self.accounts = accounts or DEMO
        self.dir = contracts_dir()
        self._made = None
        self._co2 = None
        self._feature = None

    def auth(self, user="owner") -> dict:
        return {"Authorization": basic(user, self.accounts[user])}

    async def get(self, path, params=None, user="owner", headers=None):
        return await self.c.request("GET", path, params=params, headers={**(self.auth(user) if user else {}),
                                                                           **(headers or {})})

    async def post(self, path, body, user="owner"):
        return await self.c.request("POST", path, body=body, headers={**self.auth(user),
                                                                     "Content-Type": "application/json"})

    async def value(self, path, params=None, user="owner") -> list:
        st, _, body = await self.get(path, params, user)
        assert st == 200, (path, st, body)
        return body["value"]

    # --- finding things by uid and outputName ------------------------------------------------------
    async def thing(self, uid, user="owner"):
        v = await self.value(f"{V}/Things", {"$filter": f"properties/uid eq {q(uid)}", "$orderby": "id asc"}, user)
        return v[0] if v else None

    async def profile(self, user="owner") -> dict:
        t = await self.thing(URN + "profile", user)
        assert t, "no Thing urn:x-barge:profile"
        prof = (t.get("properties") or {}).get("profile")
        assert isinstance(prof, dict), "the profile Thing has no properties/profile"
        return prof

    async def streams(self, uid, user="owner", kind="MultiDatastreams") -> list:
        t = await self.thing(uid, user)
        assert t, f"no Thing {uid}"
        return await self.value(f"{V}/Things({t['@iot.id']})/{kind}", {"$top": "1000"}, user)

    async def stream(self, uid, output, user="owner"):
        kind = "Datastreams" if log_output(output) else "MultiDatastreams"
        return next((d for d in await self.streams(uid, user, kind) if d["properties"]["outputName"] == output), None)

    async def weather(self, sensor="bow"):
        """A sensor's weather MultiDatastream of an imported dataset, ``weather__{dataset}``."""
        d = next((d for d in await self.streams(f"{URN}sensor:{sensor}")
                  if d["properties"]["outputName"].startswith("weather")), None)
        assert d, f"no weather MultiDatastream on the {sensor} sensor"
        return d

    async def capability(self, uid, name, user="owner"):
        t = await self.thing(uid, user)
        if t is None:
            return None
        v = await self.value(f"{V}/Things({t['@iot.id']})/TaskingCapabilities", user=user)
        return next((c for c in v if c["properties"]["inputName"] == name), None)

    async def obs(self, kind, sid, params=None, user="owner") -> list:
        out, path, p = [], f"{V}/{kind}({sid})/Observations", dict(params or {})
        while path:
            st, _, body = await self.get(path, p, user=user)
            assert st == 200, (st, body)
            out += body["value"]
            nl = body.get("@iot.nextLink")
            path, p = (nl[nl.index(V + "/"):], None) if nl else (None, None)
            if path and "?" in path:
                path, _, query = path.partition("?")
                p = dict(kv.split("=", 1) for kv in query.split("&"))
                from urllib.parse import unquote
                p = {k: unquote(v) for k, v in p.items()}
        return out

    async def feature(self, user="owner") -> int:
        if self._feature is None:
            v = await self.value(f"{V}/FeaturesOfInterest", {"$filter": f"properties/uid eq {q(FEATURE)}"}, user)
            assert v, "no FeatureOfInterest for the barge"
            self._feature = v[0]["@iot.id"]
        return self._feature

    async def project(self, name, user) -> int:
        v = await self.value(f"{V}/Projects", {"$filter": f"name eq {q(name)}"}, user)
        assert v, f"no Project {name} for {user}"
        return v[0]["@iot.id"]

    async def outcome(self, status_ds, task_id, user="owner"):
        """A Task's outcome: its latest status report, or None."""
        v = await self.value(f"{V}/Datastreams({status_ds})/Observations",
                             {"$filter": f"result/task eq {task_id}", "$orderby": "id desc", "$top": "1"}, user)
        return v[0]["result"] if v else None

    def validate(self, instance, schema_file):
        import jsonschema

        jsonschema.Draft202012Validator(json.loads((self.dir / schema_file).read_text())).validate(instance)

    # --- resources the suite makes ------------------------------------------------------------------
    async def model_resources(self):
        """A model registers (FR-28) as svc-new-model-2: its Thing in its Project, a MultiDatastream, a capability
        and its status Datastream; each looked up first, as SensorThings' POST always creates."""
        if self._made:
            return self._made
        user = "svc-new-model-2"
        uid = URN + "process:new-model-2"
        pid = await self.project("model-new-model-2", user)
        # A new Sensor or Actuator names its Projects: the account creates one only where it holds create.
        sensor = {"name": "suite", "description": "contract suite", "encodingType": "text/plain", "metadata": uid,
                  "Projects": [{"@iot.id": pid}]}
        t = await self.thing(uid, user)
        if t is None:
            st, h, body = await self.post(f"{V}/Things", {
                "name": "New model 2", "description": "contract suite",
                "properties": {"uid": uid, "parent": URN + "process:models", "assetType": "Process"},
                "Projects": [{"@iot.id": pid}]}, user)
            assert st == 201, (st, body)
            tid = entity_id(location(h))
        else:
            tid = t["@iot.id"]
        md = await self.stream(uid, "suite", user)
        if md is None:
            st, h, body = await self.post(f"{V}/Things({tid})/MultiDatastreams", {
                "name": "Suite", "description": "contract suite", "observationType": OM + "OM_ComplexObservation",
                "multiObservationDataTypes": [OM + "OM_Measurement", OM + "OM_CategoryObservation"],
                "unitOfMeasurements": [{"name": "1", "symbol": "1", "definition": "ucum:1"},
                                       {"name": None, "symbol": None, "definition": None}],
                "ObservedProperties": [{"name": "x", "definition": DEF + "x", "description": "X"},
                                       {"name": "x_qc", "definition": DEF + "x_qc", "description": "X QC"}],
                "Sensor": sensor,
                "properties": {"outputName": "suite", "fields": [
                    {"type": "Quantity", "name": "x", "label": "X", "definition": DEF + "x", "uom": {"code": "1"}},
                    {"type": "Category", "name": "x_qc", "label": "X QC", "definition": DEF + "x_qc"}]}}, user)
            assert st == 201, (st, body)
            md_id = entity_id(location(h))
        else:
            md_id = md["@iot.id"]
        status = await self.stream(uid, "status", user)
        if status is None:
            master = json.loads((self.dir / "swe" / "status-record.json").read_text())
            st, h, body = await self.post(f"{V}/Things({tid})/Datastreams", {
                "name": "Task status", "description": "contract suite", "observationType": OM + "OM_Observation",
                "unitOfMeasurement": {"name": None, "symbol": None, "definition": None},
                "ObservedProperty": {"name": "status", "definition": DEF + "status", "description": "Task status"},
                "Sensor": sensor,
                "properties": {"outputName": "status",
                               "resultSchema": dict(master, fields=master["fields"][1:])}}, user)
            assert st == 201, (st, body)
            status_id = entity_id(location(h))
        else:
            status_id = status["@iot.id"]
        cap = await self.capability(uid, "suite", user)
        if cap is None:
            st, h, body = await self.post(f"{V}/Things({tid})/TaskingCapabilities", {
                "name": "Suite", "description": "contract suite", "properties": {"inputName": "suite"},
                "taskingParameters": {"type": "DataRecord", "name": "record", "label": "Suite", "fields": [
                    {"type": "Quantity", "name": "level", "label": "Level", "definition": DEF + "level",
                     "uom": {"code": "1"}, "constraint": {"type": "AllowedValues", "intervals": [[1, 10]]}}]},
                "Actuator": {"name": "suite", "description": "contract suite", "encodingType": "text/plain",
                             "metadata": uid, "Projects": [{"@iot.id": pid}]}}, user)
            assert st == 201, (st, body)
            cap_id = entity_id(location(h))
        else:
            cap_id = cap["@iot.id"]
        self._made = {"user": user, "uid": uid, "thing": tid, "md": md_id, "status": status_id, "cap": cap_id}
        return self._made

    async def projects_of(self, thing_id, user="owner") -> list:
        """A Thing's Projects as references: what a new Sensor or Actuator under it names."""
        return [{"@iot.id": p["@iot.id"]} for p in await self.value(f"{V}/Things({thing_id})/Projects", user=user)]

    async def co2(self):
        """A CO₂ MultiDatastream under the bow's analyser, made as the importer makes them (§7), with one
        observation."""
        if self._co2:
            return self._co2
        an = await self.thing(URN + "sensor:bow:co2", "svc-importer")
        assert an, "no bow CO₂ analyser for the importer"
        st, h, body = await self.post(f"{V}/Things({an['@iot.id']})/MultiDatastreams", {
            "name": "Bow CO₂ (suite)", "description": "contract suite", "observationType": OM + "OM_ComplexObservation",
            "multiObservationDataTypes": [OM + "OM_Measurement"],
            "unitOfMeasurements": [{"name": "[ppm]", "symbol": "[ppm]", "definition": "ucum:[ppm]"}],
            "ObservedProperties": [{"name": "co2", "definition": DEF + "co2", "description": "CO₂"}],
            "Sensor": {"name": "suite", "description": "contract suite", "encodingType": "text/plain",
                       "metadata": "co2", "Projects": await self.projects_of(an["@iot.id"], "svc-importer")},
            "properties": {"outputName": "co2__suite", "fields": [
                {"type": "Quantity", "name": "co2", "label": "CO₂", "definition": DEF + "co2",
                 "uom": {"code": "[ppm]"}}]}}, "svc-importer")
        assert st == 201, f"the importer's account could not create a CO₂ MultiDatastream: {st} {body}"
        md = entity_id(location(h))
        st, _, body = await self.post(f"{V}/MultiDatastreams({md})/Observations", {
            "phenomenonTime": "2031-04-07T00:00:00Z", "result": [431.0],
            "FeatureOfInterest": {"@iot.id": await self.feature("svc-importer")}}, "svc-importer")
        assert st == 201, (st, body)
        self._co2 = {"thing": an["@iot.id"], "md": md}
        return self._co2


# --- what we need of any server -------------------------------------------------------------------------
@need
async def the_service_root_lists_what_we_use(x: Ctx):
    """The service root names the entity sets this system uses, and claims MultiDatastream and tasking."""
    st, _, body = await x.get(V)
    assert st == 200, (st, body)
    names = {e["name"] for e in body["value"]}
    for n in ("Things", "Datastreams", "MultiDatastreams", "FeaturesOfInterest", "TaskingCapabilities", "Tasks",
              "Projects"):
        assert n in names, f"the service root does not list {n}"
    conf = " ".join((body.get("serverSettings") or {}).get("conformance", []))
    assert "multi-datastream" in conf, "the server does not claim the MultiDatastream extension"


@need
async def credentials_are_needed_everywhere(x: Ctx):
    """AT-49: every request without valid credentials is refused with 401, the profile included."""
    for path in (V, f"{V}/Things", f"{V}/MultiDatastreams"):
        st, _, _ = await x.get(path, user=None)
        assert st == 401, f"{path} without credentials answered {st}"
        st, _, _ = await x.c.request("GET", path, headers={"Authorization": basic("owner", "wrong")})
        assert st == 401, f"{path} with a wrong password answered {st}"
    d = await x.weather()
    st, _, _ = await x.get(f"{V}/MultiDatastreams({d['@iot.id']})/Observations", user=None)
    assert st == 401, f"observations without credentials answered {st}"


@need
async def every_thing_is_found_by_uid_and_the_tree_by_parent(x: Ctx):
    """Flat Things, the parent's uid in properties (the plan's decision, 2026-12-01): each found by
    ``properties/uid``, children by ``properties/parent``."""
    for uid in (URN + "platform:barge", URN + "sensor:bow", URN + "sensor:stern", URN + "sensor:bow:co2",
                URN + "sensor:stern:co2", URN + "process:models", URN + "workspace:owner", URN + "importer"):
        assert await x.thing(uid), f"{uid} not found by properties/uid"
    kids = await x.value(f"{V}/Things", {"$filter": f"properties/parent eq {q(URN + 'platform:barge')}"})
    assert {URN + "sensor:bow", URN + "sensor:stern"} <= {t["properties"]["uid"] for t in kids}


@need
async def the_profile_is_a_things_properties(x: Ctx):
    """FR-41: the declared profile is ``properties/profile`` of the Thing ``urn:x-barge:profile``, read with
    credentials like everything else; valid against its schema."""
    x.validate(await x.profile(), "profile.schema.json")


def _field(d: dict, name: str):
    props = d.get("properties") or {}
    fields = props.get("fields") or (props.get("resultSchema") or {}).get("fields") or []
    return next((f for f in fields if f["name"] == name), None)


@need
async def every_essential_is_found(x: Ctx):
    """FR-40, FR-40a: each essential the profile names, found by uid and outputName, with its type and unit. A
    template essential (``{dataset}``) must be met by some dataset (D-301)."""
    prof = await x.profile()
    missing = []
    for e in prof["essentials"]:
        if e.get("kind") == "controlstream":
            if await x.capability(e["system"], e["datastream"]) is None:
                missing.append(e["id"])
            continue
        if "{dataset}" in e["datastream"]:
            prefix = e["datastream"].replace("{dataset}", "")
            kind = "Datastreams" if log_output(prefix) else "MultiDatastreams"
            found = [y for y in await x.streams(e["system"], kind=kind)
                     if y["properties"]["outputName"].startswith(prefix)]
        else:
            d = await x.stream(e["system"], e["datastream"])
            found = [d] if d else []
        ok = False
        for d in found:
            f = _field(d, e["field"])
            if f is not None and f["type"] == e["type"] and (not e.get("uom") or (f.get("uom") or {}).get("code") == e["uom"]):
                ok = True
                break
        if not ok:
            missing.append(e["id"])
    assert not missing, f"essentials not found: {missing}"


@need
async def the_importer_offers_its_catalogue_status_and_import(x: Ctx):
    """§7: the importer's Thing, its ``catalogue`` and ``status`` Datastreams and ``import`` capability, as the
    masters declare them; every catalogue row names a file, and ``records`` is 0 until the file is imported."""
    uid = URN + "importer"
    d = await x.stream(uid, "catalogue")
    assert d, "no catalogue Datastream"
    master = json.loads((x.dir / "swe" / "catalogue-record.json").read_text())
    got = [(f["name"], f["type"]) for f in d["properties"]["resultSchema"]["fields"]]
    assert got == [(f["name"], f["type"]) for f in master["fields"][1:]], got
    for o in await x.obs("Datastreams", d["@iot.id"], {"$top": "1000"}):
        r = o["result"]
        assert r["file"] and r["status"] in ("not-imported", "importing", "imported", "changed", "superseded"), r
        if r["status"] in ("not-imported", "importing"):
            assert r["records"] == 0 and r["dataset"] == "", r
    assert await x.stream(uid, "status"), "no status Datastream on the importer"
    c = await x.capability(uid, "import")
    assert c, "no import TaskingCapability"
    fields = {f["name"]: f for f in c["taskingParameters"]["fields"]}
    assert list(fields) == ["action", "file"] and fields["action"]["constraint"]["values"] == ["import", "rescan"]


@need
async def a_sensor_record_has_quality_flags(x: Ctx):
    """FR-24: each quantity of a weather record has its QARTOD flag, a Category, in the same MultiDatastream."""
    d = await x.weather()
    names = [f["name"] for f in d["properties"]["fields"]]
    assert len(names) == len(d["multiObservationDataTypes"]) == len(d["unitOfMeasurements"])
    for f in d["properties"]["fields"]:
        if f["type"] == "Quantity":
            qc = _field(d, f["name"] + "_qc")
            assert qc and qc["type"] == "Category", f"{f['name']} has no QC flag"
    i = names.index("air_temperature")
    assert d["multiObservationDataTypes"][i].endswith("OM_Measurement") and d["unitOfMeasurements"][i]["symbol"] == "Cel"


@need
async def observations_by_time_latest_and_pages(x: Ctx):
    """FR-26: a phenomenonTime interval, the latest by id, $top with @iot.nextLink, and dataArray."""
    d = await x.weather()
    sid = d["@iot.id"]
    first = await x.value(f"{V}/MultiDatastreams({sid})/Observations", {"$orderby": "phenomenonTime asc", "$top": "1"})
    assert first, "no observations"
    t0 = first[0]["phenomenonTime"].split("/")[0]
    st, _, body = await x.get(f"{V}/MultiDatastreams({sid})/Observations", {
        "$filter": f"phenomenonTime ge {t0} and phenomenonTime lt {t0[:14]}10:00Z", "$orderby": "phenomenonTime asc",
        "$top": "200", "$count": "true"})
    assert st == 200, (st, body)
    assert body["@iot.count"] == 600 and len(body["value"]) == 200 and body.get("@iot.nextLink"), body.get("@iot.count")
    assert len(body["value"][0]["result"]) == len(d["properties"]["fields"])
    st, _, body = await x.get(f"{V}/MultiDatastreams({sid})/Observations", {
        "$filter": f"phenomenonTime ge {t0}", "$orderby": "phenomenonTime asc", "$top": "3",
        "$resultFormat": "dataArray", "$select": "phenomenonTime,result"})
    assert st == 200, (st, body)
    block = body["value"][0]
    assert block["components"] == ["phenomenonTime", "result"] and len(block["dataArray"]) == 3, block
    latest = await x.value(f"{V}/MultiDatastreams({sid})/Observations", {"$orderby": "id desc", "$top": "1"})
    assert len(latest) == 1


@need
async def a_model_registers_by_looking_up_then_creating(x: Ctx):
    """FR-28, AT-29: a model's Thing, made in its own Project, is found again by uid; so are its MultiDatastream
    (by outputName) and its capability (by inputName)."""
    m = await x.model_resources()
    t = await x.thing(m["uid"], m["user"])
    assert t and t["@iot.id"] == m["thing"], "the model's Thing is not found by uid"
    assert t["properties"]["parent"] == URN + "process:models"
    assert (await x.stream(m["uid"], "suite", m["user"]))["@iot.id"] == m["md"]
    assert (await x.capability(m["uid"], "suite", m["user"]))["@iot.id"] == m["cap"]
    assert await x.thing(m["uid"], "friend"), "a model's open Thing is read by every user"


@need
async def observations_with_a_missing_value_one_and_many(x: Ctx):
    """§9.1: a missing value is JSON null, both ways; one observation per POST, or many with CreateObservations."""
    m = await x.model_resources()
    fid = await x.feature(m["user"])
    st, _, body = await x.post(f"{V}/MultiDatastreams({m['md']})/Observations", {
        "phenomenonTime": "2031-04-07T00:00:00Z", "result": [None, "2"], "FeatureOfInterest": {"@iot.id": fid}},
        m["user"])
    assert st == 201, (st, body)
    st, _, body = await x.post(f"{V}/CreateObservations", [{
        "MultiDatastream": {"@iot.id": m["md"]}, "components": ["phenomenonTime", "result", "FeatureOfInterest/id"],
        "dataArray": [["2031-04-07T00:00:01Z", [1.5, "1"], fid], ["2031-04-07T00:00:02Z", [2.5, "1"], fid]]}],
        m["user"])
    assert st == 201 and isinstance(body, list) and len(body) == 2 and "error" not in body, (st, body)
    got = await x.value(f"{V}/MultiDatastreams({m['md']})/Observations", {
        "$filter": "phenomenonTime ge 2031-04-07T00:00:00Z and phenomenonTime le 2031-04-07T00:00:02Z",
        "$orderby": "phenomenonTime asc"}, m["user"])
    assert [o["result"] for o in got[:3]] == [[None, "2"], [1.5, "1"], [2.5, "1"]], [o["result"] for o in got]


@need
async def tasks_reach_a_subscriber_and_status_is_observed(x: Ctx):
    """FR-27, §9.2: a receiver subscribed to its capability's MQTT topic gets each Task at once, with every
    parameter; it reports on its status Datastream; the sender reads the outcome by ``result/task``."""
    m = await x.model_resources()
    topic = f"{V}/TaskingCapabilities({m['cap']})/Tasks"
    sub = await x.c.open_topic(topic, x.auth(m["user"]))
    try:
        assert sub.status == 200, sub.status
        await asyncio.sleep(0.5)  # the subscription is in place before the Task is made
        st, h, body = await x.post(f"{V}/TaskingCapabilities({m['cap']})/Tasks", {"taskingParameters": {"level": 4}})
        assert st == 201, (st, body)
        tid = entity_id(location(h))
        line = await sub.next_line(15)
        assert line, "no Task reached the subscriber"
        task = json.loads(line)
        assert task["@iot.id"] == tid and task["taskingParameters"] == {"level": 4}, task
    finally:
        await sub.close()
    fid = await x.feature(m["user"])
    for code in ("ACCEPTED", "COMPLETED"):
        st, _, body = await x.post(f"{V}/Datastreams({m['status']})/Observations", {
            "phenomenonTime": "2031-04-07T00:00:00Z", "result": {"task": tid, "code": code, "message": ""},
            "FeatureOfInterest": {"@iot.id": fid}}, m["user"])
        assert st == 201, (st, body)
    out = await x.outcome(m["status"], tid)
    assert out and out["code"] == "COMPLETED", out


@need
async def restricted_things_are_absent(x: Ctx):
    """FR-93, AT-55: a weather-only role does not see the CO₂ analysers, their MultiDatastreams or observations: not
    listed, and 404 when named; on MQTT it gets none of their observations. Owner and emissions read them."""
    c = await x.co2()
    assert await x.thing(URN + "sensor:bow:co2", "friend") is None, "friend finds a CO₂ analyser by uid"
    listed = {t["properties"]["uid"] for t in await x.value(f"{V}/Things", {"$top": "1000"}, "friend")}
    assert not any(u.endswith(":co2") for u in listed), "friend lists a CO₂ analyser"
    st, _, _ = await x.get(f"{V}/Things({c['thing']})", user="friend")
    assert st == 404, f"a CO₂ analyser named by id answered {st} to friend"
    st, _, _ = await x.get(f"{V}/MultiDatastreams({c['md']})/Observations", user="friend")
    assert st in (403, 404), f"CO₂ observations answered {st} to friend"
    mds = await x.value(f"{V}/MultiDatastreams", {"$top": "10000"}, "friend")
    assert not any(d["properties"]["outputName"].startswith("co2") for d in mds), "friend lists a CO₂ stream"
    for user in ("owner", "analyst"):
        got = await x.value(f"{V}/MultiDatastreams({c['md']})/Observations", user=user)
        assert got, f"{user} does not read CO₂"
    friend = await x.c.open_topic(f"{V}/MultiDatastreams({c['md']})/Observations", x.auth("friend"))
    owner = await x.c.open_topic(f"{V}/MultiDatastreams({c['md']})/Observations", x.auth("owner"))
    try:
        await asyncio.sleep(0.5)
        st, _, body = await x.post(f"{V}/MultiDatastreams({c['md']})/Observations", {
            "phenomenonTime": "2031-04-07T00:00:01Z", "result": [432.0],
            "FeatureOfInterest": {"@iot.id": await x.feature("svc-importer")}}, "svc-importer")
        assert st == 201, (st, body)
        assert await owner.next_line(10), "the owner got no CO₂ observation on MQTT"
        leak = await friend.next_line(1.5)
        assert leak is None, f"friend got a CO₂ observation on MQTT: {leak[:300]}"
    finally:
        await friend.close()
        await owner.close()


@need
async def workspaces_are_private(x: Ctx):
    """FR-93, AT-52: another user's workspace is absent; one's own is there."""
    assert await x.thing(URN + "workspace:friend", "friend"), "friend does not find its own workspace"
    assert await x.thing(URN + "workspace:owner", "friend") is None, "friend finds the owner's workspace"
    assert await x.thing(URN + "workspace:friend", "owner") is None, "the owner finds friend's workspace"


@need
async def creating_only_where_allowed(x: Ctx):
    """§9.3, AT-52: a user creates only in its own workspace; a service account only in its own Projects."""
    m = await x.model_resources()
    bow = await x.thing(URN + "sensor:bow")
    ws = await x.thing(URN + "workspace:friend", "friend")
    body = {"name": "x", "description": "x", "observationType": OM + "OM_Observation",
            "unitOfMeasurement": {"name": None, "symbol": None, "definition": None},
            "ObservedProperty": {"name": "x", "definition": DEF + "x", "description": "x"},
            "Sensor": {"name": "x", "description": "x", "encodingType": "text/plain", "metadata": "x",
                       "Projects": await x.projects_of(ws["@iot.id"], "friend")},
            "properties": {"outputName": "data-of-interest", "resultSchema": {
                "type": "DataRecord", "fields": [{"type": "Text", "name": "record", "label": "Record",
                                                  "definition": DEF + "record"}]}}}
    for user in ("friend", "svc-new-model-2"):
        st, _, _ = await x.post(f"{V}/Things({bow['@iot.id']})/Datastreams", body, user)
        assert st == 403, f"{user} created under the bow sensor: {st}"
    pub = await x.project("public", "friend")
    st, _, _ = await x.post(f"{V}/Things", {"name": "x", "description": "x", "properties": {"uid": URN + "x"},
                                            "Projects": [{"@iot.id": pub}]}, "friend")
    assert st == 403, f"friend created a Thing in the public Project: {st}"
    st, _, b = await x.post(f"{V}/Things({ws['@iot.id']})/Datastreams", body, "friend")
    assert st == 201, f"friend could not create in its own workspace: {st} {b}"
    st, _, _ = await x.post(f"{V}/Things({m['thing']})/Datastreams", body, "svc-importer")
    assert st == 403, f"the importer created under another service's Thing: {st}"


@need
async def tasks_only_where_allowed(x: Ctx):
    """§9.3, FR-112a: every user tasks the importer; a capability in a private Project is absent to friend."""
    c = await x.capability(URN + "importer", "import", "friend")
    assert c, "friend does not find the import capability"
    st, _, body = await x.post(f"{V}/TaskingCapabilities({c['@iot.id']})/Tasks",
                               {"taskingParameters": {"action": "rescan", "file": ""}}, "friend")
    assert st == 201, f"friend could not task the importer: {st} {body}"
    co2 = await x.thing(URN + "sensor:bow:co2")
    caps = await x.value(f"{V}/TaskingCapabilities", {"$top": "1000"}, "friend")
    assert all(cp["@iot.id"] for cp in caps)
    st, _, _ = await x.get(f"{V}/Things({co2['@iot.id']})/TaskingCapabilities", user="friend")
    assert st == 404, f"friend read the capabilities of a restricted Thing: {st}"


@need
async def nothing_is_replaced_or_deleted(x: Ctx):
    """§9.1, D-224: PATCH, PUT and DELETE are refused with 403 for every account: none holds an update or delete
    role; nothing is removed."""
    d = await x.weather()
    for user in ("owner", "svc-importer"):
        for method in ("PATCH", "PUT", "DELETE"):
            st, _, _ = await x.c.request(method, f"{V}/MultiDatastreams({d['@iot.id']})", body={"name": "x"},
                                         headers={**x.auth(user), "Content-Type": "application/json"})
            assert st in (401, 403), f"{method} as {user} answered {st}"
    assert (await x.weather())["@iot.id"] == d["@iot.id"]


# --- what the stand-ins also do -------------------------------------------------------------------------
@standin
async def refusals_and_401_challenges(x: Ctx):
    """§9.1: 401 carries WWW-Authenticate (the relay drops it, D-226); application errors are FROST's JSON."""
    st, h, _ = await x.get(f"{V}/Things", user=None)
    assert st == 401 and "basic" in {k.lower(): v for k, v in h.items()}.get("www-authenticate", "").lower()
    st, _, body = await x.get(f"{V}/Nothing")
    assert st == 404 and isinstance(body, dict) and body.get("type") == "error", (st, body)


@standin
async def query_options_outside_the_subset_are_refused(x: Ctx):
    """docs/sta-subset.md: a $filter the stand-in does not offer is refused with 400 naming what it offers, so a
    client cannot come to rely on more than FROST-Server and the stand-ins share."""
    st, _, body = await x.get(f"{V}/Things", {"$filter": "substringof('bow', name)"})
    assert st == 400, (st, body)
    st, _, body = await x.get(f"{V}/Things", {"$apply": "x"})
    assert st == 400, (st, body)


@standin
async def an_observation_needs_its_feature(x: Ctx):
    """FROST needs a FeatureOfInterest when the Thing has no Location (none has, here)."""
    m = await x.model_resources()
    st, _, _ = await x.post(f"{V}/MultiDatastreams({m['md']})/Observations",
                            {"phenomenonTime": "2031-04-07T00:00:03Z", "result": [1.0, "1"]}, m["user"])
    assert st in (400, 409), st


async def run(client, groups=("need", "standin"), accounts=None) -> list[dict]:
    """Run the suite; one result per test: {name, group, outcome, detail}. Never raises."""
    x = Ctx(client, accounts)
    out = []
    for group, tests in (("need", NEED), ("standin", STANDIN)):
        if group not in groups:
            continue
        for t in tests:
            try:
                await t(x)
                out.append({"name": t.__name__, "group": group, "outcome": "passed", "detail": ""})
            except Skip as e:
                out.append({"name": t.__name__, "group": group, "outcome": "skipped", "detail": str(e)})
            except Exception as e:  # noqa: BLE001 - reported, the suite goes on
                out.append({"name": t.__name__, "group": group, "outcome": "failed",
                            "detail": f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}"})
    return out
