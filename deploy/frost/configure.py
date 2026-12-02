#!/usr/bin/env python3
"""Configure a fresh FROST-Server for barge-monitor: what the stand-ins' server configuration makes (§6, §9.3).

Run once after ``docker compose up -d``::

    python deploy/frost/configure.py [--root http://localhost:8080/FROST-Server] [--db "host=localhost ..."]

It makes, from ``backend/barge/accounts.py`` and ``backend/barge/server.py`` (the same tables the stand-ins read):

* the ``user`` and ``taskcreate`` roles (FROST is set to need ``user`` to read or create at all, so that its global
  ``read`` and ``create`` roles bypass nothing: ``frost.env``); admin's ``user`` role is written straight into the
  database, as nothing else can make it before admin can read;
* every account, with its global roles (``accounts.global_roles``);
* the Projects and each account's roles in them (``accounts.project_roles``), from its role now: a role changed
  later is a change of ``UserProjectRoles`` (FR-116);
* the Things of the installation (``server.installation``), the profile Thing among them, and the
  FeatureOfInterest every observation names.

It looks up before it creates, so a second run changes nothing. DEMO CREDENTIALS (PR-07): admin/admin and the
accounts' passwords are the demonstrator's.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from barge import accounts as A  # noqa: E402
from barge.server import PROFILE, contracts_dir, installation, installation_feature  # noqa: E402

V = "v1.1"


def q(s: str) -> str:
    return quote("'" + s.replace("'", "''") + "'", safe="")


class Frost:
    def __init__(self, root: str, user="admin", password="admin"):
        self.c = httpx.Client(base_url=root.rstrip("/") + "/", auth=(user, password), timeout=60, trust_env=False)

    def get(self, path):
        r = self.c.get(path)
        r.raise_for_status()
        return r.json()

    def post(self, path, body):
        r = self.c.post(path, json=body)
        if r.status_code != 201:
            raise RuntimeError(f"POST {path}: {r.status_code} {r.text[:300]}")
        loc = r.headers.get("location", "")
        key = loc[loc.rindex("(") + 1:-1] if "(" in loc else ""
        return int(key) if key.isdigit() else key.strip("'")

    def first(self, path):
        v = self.get(path).get("value", [])
        return v[0] if v else None


def bootstrap(db: str) -> None:
    """The ``user`` role, and admin holding it: straight into FROST's tables (the API refuses admin until then)."""
    import psycopg

    with psycopg.connect(db) as con:
        con.execute("""insert into "ROLES" ("ROLE_NAME", "DESCRIPTION") values ('user', 'May log in'),
                       ('taskcreate', 'Create Tasks') on conflict do nothing""")
        con.execute("""insert into "USER_ROLES" ("USER_NAME", "ROLE_NAME") select 'admin', 'user'
                       where not exists (select 1 from "USER_ROLES" where "USER_NAME" = 'admin' and "ROLE_NAME" = 'user')""")


def wait_until_admin_reads(f: Frost, timeout=60.0) -> None:
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        try:
            if f.c.get(f"{V}/Things?$top=1").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(1)
    raise SystemExit("FROST does not let admin read: is it up, and did the bootstrap reach its database?")


def configure(f: Frost, log=print) -> dict:
    accts = A.Accounts().by_user
    for a in accts.values():
        if f.c.get(f"{V}/Users({q(a.user)})").status_code == 404:
            f.post(f"{V}/Users", {"username": a.user, "userpass": a.password,
                                  "Roles": [{"rolename": r} for r in sorted(A.global_roles(a))]})
    log(f"accounts: {len(accts)}")
    pid = {}
    for name, public, description in A.projects():
        p = f.first(f"{V}/Projects?$filter=name eq {q(name)}")
        pid[name] = p["@iot.id"] if p else f.post(f"{V}/Projects", {"name": name, "description": description,
                                                                      "public": public})
    have = {(u["User"]["username"], u["Role"]["rolename"], u["Project"]["@iot.id"])
            for u in f.get(f"{V}/UserProjectRoles?$expand=User,Role,Project&$top=10000")["value"]}
    n = 0
    for a in accts.values():
        for name in pid:
            for role in sorted(A.project_roles(a, name)):
                if (a.user, role, pid[name]) not in have:
                    f.post(f"{V}/UserProjectRoles", {"User": {"username": a.user}, "Role": {"rolename": role},
                                                     "Project": {"@iot.id": pid[name]}})
                    n += 1
    log(f"projects: {len(pid)}; project roles added: {n}")
    profile = json.loads((contracts_dir() / PROFILE).read_text())
    things = {}
    for t in installation(profile):
        old = f.first(f"{V}/Things?$filter=properties/uid eq {q(t['uid'])}&$orderby=id asc")
        if old:
            things[t["key"]] = old["@iot.id"]
            continue
        props = {"uid": t["uid"], "definition": t["definition"], "assetType": t["assetType"], **(t.get("extra") or {})}
        if t.get("parent"):
            props["parent"] = t["parent"]
        things[t["key"]] = f.post(f"{V}/Things", {"name": t["name"], "description": t["description"],
                                                  "properties": props, "Projects": [{"@iot.id": pid[t["project"]]}]})
    log(f"things: {len(things)}")
    feat = installation_feature()
    if not f.first(f"{V}/FeaturesOfInterest?$filter=properties/uid eq {q(feat['uid'])}"):
        # No position is recorded (the platform records none): a placeholder point, said to be one.
        f.post(f"{V}/FeaturesOfInterest", {
            "name": feat["name"], "description": feat["description"], "encodingType": "application/geo+json",
            "feature": {"type": "Point", "coordinates": [0, 0]},
            "properties": {"uid": feat["uid"], "note": "no position is recorded: the point is a placeholder"},
            "Projects": [{"@iot.id": pid[feat["project"]]}]})
    return {"projects": pid, "things": things}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default="http://localhost:8080/FROST-Server")
    ap.add_argument("--db", default="host=localhost port=5432 user=sensorthings password=frost dbname=sensorthings")
    a = ap.parse_args()
    bootstrap(a.db)
    f = Frost(a.root)
    wait_until_admin_reads(f)
    configure(f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
