#!/usr/bin/env python3
"""AT-32: the contract suite against a stock FROST-Server, configured as ``deploy/frost`` says, talking to it directly.

What runs, all on this machine:

* **FROST-Server** 2.8.3 and PostGIS, from ``deploy/frost/docker-compose.yml`` (started beforehand: ``docker
  compose up -d``), with the Projects plugin and its Observation rule fixed for MultiDatastreams;
* the **configuration**, ``deploy/frost/configure.py``: accounts, Projects, project roles, the installation's Things,
  the profile Thing and the feature of interest;
* the **CSV importer** and the **core models**, as FROST's clients (``deploy/frost/clients.py``): the importer
  imports Mission A (the first ``--rows`` rows; ``--copy`` for the bulk path), the models process it;
* then the **contract suite**, ``contract_suite/suite.py``, unchanged, straight to FROST: HTTP for requests and
  FROST's MQTT for topics.

It prints pass or fail for every check. ``need`` checks are AT-32; ``standin`` checks are what the stand-ins do to
stay faithful to FROST (§9.1), for information.

    python backend/independent/at32_frost.py [--root http://localhost:8080/FROST-Server] [--copy] [--json out.json]

Needs ``paho-mqtt`` and ``psycopg`` beside ``backend/requirements-dev.txt``. Exit status 0 only if every ``need``
check passes. Run it on a fresh FROST: a second run finds the first run's datasets and Tasks.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEPLOY = ROOT / "deploy" / "frost"
for p in (HERE.parent, HERE.parent / "models", DEPLOY):
    sys.path.insert(0, str(p))

import httpx  # noqa: E402

import clients  # noqa: E402
import configure as frost_setup  # noqa: E402
from contract_suite import suite  # noqa: E402
from mqtt_stream import Topic  # noqa: E402


class Client:
    """The suite's client: HTTP to FROST, and MQTT for topics."""

    def __init__(self, root: str, mqtt=("localhost", 1883)):
        self.base = root.rstrip("/") + "/"
        self.mqtt = mqtt

    async def request(self, method, path, params=None, body=None, headers=None):
        async with httpx.AsyncClient(base_url=self.base, timeout=90, trust_env=False) as c:
            r = await c.request(method, path, params=params, json=body, headers=headers)
            return r.status_code, dict(r.headers), suite.read_body(r.content)

    async def open_topic(self, topic, headers=None):
        auth = (headers or {}).get("Authorization", "")
        user, _, pw = base64.b64decode(auth.split(" ", 1)[-1]).decode().partition(":")
        return await Topic.open(*self.mqtt, user, pw, topic)


async def wait_for(cond, timeout: float, step: float = 0.25) -> float | None:
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        if cond():
            return round(time.monotonic() - t, 1)
        await asyncio.sleep(step)
    return None


async def run_once(root: str, db: str, folder: Path, rows: int, copy: bool, log) -> dict:
    out = {"setup": {}}
    tasks = []
    try:
        frost_setup.bootstrap(db)
        f = frost_setup.Frost(root)
        frost_setup.wait_until_admin_reads(f)
        made = frost_setup.configure(f, log=log)
        out["setup"]["things"] = len(made["things"])
        conn = clients.Connection(root)
        imp = clients.FrostImporter(conn, folder, db if copy else None, rows, log=log)
        await imp.start()
        tasks.append(imp.task)
        out["setup"]["import"] = imp.rate
        models = clients.FrostModels(conn)
        tasks.append(asyncio.ensure_future(models.run()))
        out["setup"]["models_live_after_s"] = await wait_for(models.live, 600)
        out["setup"]["models"] = models.phases()
        log(f"models: {out['setup']['models']}")
        out["results"] = await suite.run(Client(root, conn.mqtt))
    except Exception as e:  # noqa: BLE001 - reported
        out["error"] = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=6)}"
    finally:
        for t in tasks:
            t.cancel()
    return out


def report(out: dict) -> tuple[int, int]:
    print("\n=== The contract suite against FROST-Server 2.8.3, directly (AT-32) ===")
    if "error" in out:
        print("SET-UP FAILED:", out["error"])
    passed = total = 0
    for r in out.get("results", []):
        mark = {"passed": "PASS", "failed": "FAIL", "skipped": "SKIP"}[r["outcome"]]
        why = " -- " + r["detail"].splitlines()[0][:300] if r["outcome"] != "passed" else ""
        print(f"  {mark}  {r['group']:<7} {r['name']}{why}")
        if r["group"] == "need":
            total += 1
            passed += r["outcome"] == "passed"
    print(f"  need: {passed} of {total} passed")
    return passed, total


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default="http://localhost:8080/FROST-Server")
    ap.add_argument("--db", default=clients.DB)
    ap.add_argument("--folder", default=str(ROOT / "web" / "public" / "data" / "folder"))
    ap.add_argument("--rows", type=int, default=900, help="rows of Mission A imported (0: all)")
    ap.add_argument("--copy", action="store_true", help="import through the bulk path (COPY)")
    ap.add_argument("--json", help="write every result to this file")
    a = ap.parse_args()
    folder = Path(a.folder)
    if not (folder / "index.json").exists():
        raise SystemExit(f"no data folder at {folder}: python scripts/build_data_folder.py")
    log = lambda m: print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)  # noqa: E731
    out = asyncio.run(run_once(a.root, a.db, folder, a.rows, a.copy, log))
    passed, total = report(out)
    if a.json:  # the record: each check's first line of detail, without tracebacks (no local paths)
        for x in out.get("results", []):
            x["detail"] = x["detail"].splitlines()[0][:400] if x["detail"] else ""
        if "error" in out:
            out["error"] = out["error"].splitlines()[0][:400]
        Path(a.json).write_text(json.dumps({"server": "FROST-Server 2.8.3 (fraunhoferiosb/frost-server:2.8.3), "
                                            "configured by deploy/frost", "date": time.strftime("%Y-%m-%d"),
                                            "rows_imported": a.rows, "bulk_path": a.copy, "run": out},
                                           indent=1, default=str) + "\n")
    ok = "error" not in out and passed == total and total > 0
    print(f"\nAT-32: {'PASSED' if ok else 'NOT PASSED'} ({passed} of {total} need checks)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
