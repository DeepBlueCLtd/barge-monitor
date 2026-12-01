"""The server as a configured FROST-Server (interfaces §9.1-§9.4), in CPython: what the contract suite cannot reach
from outside (the admin stub, restarts, the capture). AT-11, AT-29, AT-38, AT-39, AT-49, AT-53."""
import json

import pytest

from barge import accounts as A
from barge.api import V, ServerUnavailable
from tests.helpers import Rig, task_id

DEF = "https://deepbluecltd.github.io/barge-monitor/def/"
OM = "http://www.opengis.net/def/observationType/OGC-OM/2.0/"


@pytest.fixture(scope="module")
def r():
    return Rig()


def projects_of(r, thing_id, user):
    return [{"@iot.id": p["@iot.id"]} for p in r.get(f"{V}/Things({thing_id})/Projects", user=user)[1]["value"]]


def co2_md(r, thing_id, user, output):
    return {"name": "CO₂", "description": "test", "observationType": OM + "OM_ComplexObservation",
            "multiObservationDataTypes": [OM + "OM_Measurement"],
            "unitOfMeasurements": [{"name": "[ppm]", "symbol": "[ppm]", "definition": "ucum:[ppm]"}],
            "ObservedProperties": [{"name": "co2", "definition": DEF + "co2", "description": "CO₂"}],
            "Sensor": {"name": "test", "description": "test", "encodingType": "text/plain", "metadata": "test",
                       "Projects": projects_of(r, thing_id, user)},
            "properties": {"outputName": output, "fields": [
                {"type": "Quantity", "name": "co2", "label": "CO₂", "definition": DEF + "co2", "uom": {"code": "[ppm]"}}]}}


def test_at49_credentials_are_needed_and_the_challenge_is_basic(r):
    for path in (V, f"{V}/Things", f"{V}/Things({r.sid('bow')})/MultiDatastreams"):
        st, body, resp = r.get(path, user=False)
        assert st == 401 and resp.headers["www-authenticate"].lower().startswith("basic"), path
        assert resp.headers["content-type"].startswith("text/html") and "401" in body
    resp = r.request("GET", V, headers={"Authorization": A.basic("owner", "demo-friend")}, user=False)
    assert resp.status_code == 401


def test_at59_a_role_change_takes_effect_on_the_next_request(r):
    """FR-116, D-151: the server reads the user-to-role assignment on every request; a restricted Thing is absent
    (404) to a role without CO₂, and there once the role has it."""
    bow_co2 = r.systems()["urn:x-barge:sensor:bow:co2"]
    resp = r.request("POST", f"{V}/Things({bow_co2})/MultiDatastreams",
                     json=co2_md(r, bow_co2, "svc-importer", "co2__test"), user="svc-importer")
    assert resp.status_code == 201, resp.text
    md = resp.headers["location"].rsplit("/", 1)[-1]
    assert r.get(f"{V}/Things({bow_co2})", user="friend")[0] == 404
    assert r.get(f"{V}/{md}/Observations", user="friend")[0] == 404
    r.rt.set_role("friend", "viewer-emissions")
    try:
        assert r.get(f"{V}/{md}/Observations", user="friend")[0] == 200
    finally:
        r.rt.set_role("friend", "viewer")
    assert r.get(f"{V}/{md}/Observations", user="friend")[0] == 404
    with pytest.raises(ValueError):
        r.rt.set_role("friend", "service")  # a user account takes a user's role only


def test_restricted_model_things_are_absent_too(r):
    """A model's restricted Thing (``urn:x-barge:process:*:restricted``) is in its private Project: absent to a role
    without CO₂, there for the analyst."""
    sy = r.systems(user="svc-analysis")
    tid = sy["urn:x-barge:process:analysis:restricted"]
    resp = r.request("POST", f"{V}/Things({tid})/MultiDatastreams",
                     json=co2_md(r, tid, "svc-analysis", "clusters__test"), user="svc-analysis")
    assert resp.status_code == 201, resp.text
    md = resp.headers["location"].rsplit("/", 1)[-1]
    assert r.get(f"{V}/Things({tid})", user="friend")[0] == 404
    assert r.get(f"{V}/{md}/Observations", user="friend")[0] == 404
    assert r.get(f"{V}/{md}/Observations", user="analyst")[0] == 200
    assert tid not in r.systems(user="friend").values()


def test_at29_posting_a_thing_always_creates_so_a_client_looks_up_first(r):
    """SensorThings' POST makes a new entity every time; uids are kept unique by clients, which look up first
    (csmodel's ``create_system``)."""
    pid = r.get(f"{V}/Projects", {"$filter": "name eq 'model-summaries'"}, user="svc-summaries")[1]["value"][0]["@iot.id"]
    before = [t for t in r.get(f"{V}/Things", {"$filter": "properties/uid eq 'urn:x-barge:process:summaries'"},
                               user="svc-summaries")[1]["value"]]
    assert len(before) == 1
    resp = r.request("POST", f"{V}/Things", json={"name": "Summaries", "description": "again", "properties": {
        "uid": "urn:x-barge:process:summaries"}, "Projects": [{"@iot.id": pid}]}, user="svc-summaries")
    assert resp.status_code == 201 and not resp.headers["location"].endswith(f"({before[0]['@iot.id']})")
    after = r.get(f"{V}/Things", {"$filter": "properties/uid eq 'urn:x-barge:process:summaries'",
                                  "$orderby": "id asc"}, user="svc-summaries")[1]["value"]
    assert after[0]["@iot.id"] == before[0]["@iot.id"]  # the lowest id is the one clients use


def test_at39_a_task_is_answered_at_once_and_its_outcome_is_observed(r):
    """FR-27: the Task's POST answers 201 at once; the receiver reports ACCEPTED then COMPLETED on its status
    Datastream, which the sender reads by ``result/task``."""
    resp = r.command("urn:x-barge:process:data-cleanse", "settings", {"spike_threshold": 4})
    assert resp.status_code == 201
    out = r.wait(task_id(resp))
    assert [x["code"] for x in out] == ["ACCEPTED", "COMPLETED"]
    import csmodel

    assert csmodel.outcome(out, task_id(resp))["code"] == "COMPLETED"


def test_a_bound_is_rejected_by_the_receiver_naming_it(r):
    resp = r.command("urn:x-barge:process:data-cleanse", "settings", {"spike_threshold": 40})
    assert resp.status_code == 201
    rej = r.wait(task_id(resp))[-1]
    assert rej["code"] == "REJECTED" and "spike_threshold" in rej["message"] and "[1, 10]" in rej["message"]


def test_at38_receivers_resubscribe_after_a_restart_and_starting_answers_nothing():
    r = Rig()
    assert all(x.subscribed.is_set() for x in r.rt.local.runners)
    r.rt.restart_server()
    with pytest.raises(ServerUnavailable):
        r.get(V)
    assert not r.rt.hub.subs  # every subscription ended with the server
    r.ready()
    # Each core model's capabilities (analysis has a restricted one too) and the CSV importer's, subscribed again.
    assert all(x.subscribed.is_set() for x in r.rt.local.runners) and r.rt.importer.subscribed
    assert len(r.rt.hub.subs) == 5
    resp = r.command("urn:x-barge:process:summaries", "settings", {"tendency_hours": 2})
    assert resp.status_code == 201
    assert r.wait(task_id(resp))[-1]["code"] == "COMPLETED"


def test_at53_no_captured_message_shows_a_credential(r):
    r.rt.tap.drain()
    r.get(f"{V}/Things")
    r.request("POST", f"{V}/Things({r.systems()['urn:x-barge:workspace:owner']})/Datastreams",
              json={"password": "demo-owner", "name": "x"})
    r.step(10)
    text = json.dumps(r.rt.tap.drain())
    for pw in A.DEMO_PASSWORDS:
        assert pw not in text, pw
    assert "Authorization: ****" in text


def test_tasks_are_captured_as_push(r):
    r.rt.tap.drain()
    r.command("urn:x-barge:process:summaries", "settings", {"tendency_hours": 3})
    msgs = r.rt.tap.drain()
    push = [m for m in msgs if m.get("push")]
    assert push and push[0]["src"] == "server" and push[0]["dst"] == "models" and push[0]["letter"] == "K"
    assert '"tendency_hours": 3' in push[0]["content"]
