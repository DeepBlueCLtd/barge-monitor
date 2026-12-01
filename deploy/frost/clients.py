#!/usr/bin/env python3
"""The custom components beside a stock FROST-Server: the CSV importer and the core models, as its clients.

With FROST there is nothing of ours inside the server. The importer and each model run beside it, under their own
service accounts, and use only what any client uses: the SensorThings API (``models/csmodel.py``'s ``Api``) and
FROST's MQTT for their Tasks (``mqtt_stream.py``). The one exception is the importer's bulk path (``--copy``), the
owner's choice of 2026-12-01: the dataset's entities are made through the API, then its rows are COPYed straight
into FROST's ``OBSERVATIONS`` table (triggers off, so the time extents are set here), then the catalogue
observation goes through the API, so that MQTT tells the models. Without ``--copy`` the rows go through the API
(``CreateObservations``), which is slower but needs no database access.

    python deploy/frost/clients.py [--root http://localhost:8080/FROST-Server] [--copy] [--rows N]

DEMO CREDENTIALS (PR-07): the service accounts' passwords are the demonstrator's.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (ROOT / "backend", ROOT / "backend" / "models", HERE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import csmodel  # noqa: E402
from barge import accounts as A  # noqa: E402
from barge import dialect, scoring  # noqa: E402
from barge.fields import QUANTITIES  # noqa: E402
from barge.folder import DirFolder  # noqa: E402
from barge.importer import ACCOUNT, SENSORS, UID, Importer, dataset_id, master, weather_schema  # noqa: E402
from barge.local_models import CORE  # noqa: E402
from barge.store import URN  # noqa: E402
from mqtt_stream import Topic  # noqa: E402

DB = "host=localhost port=5432 user=sensorthings password=frost dbname=sensorthings"


class Connection:
    """HTTP and MQTT to one FROST-Server, as ``csmodel.Api`` wants them (``transport``, ``stream``)."""

    def __init__(self, root: str, mqtt_port: int = 1883):
        self.root = root.rstrip("/")
        self.mqtt = (urlsplit(self.root).hostname or "localhost", mqtt_port)
        self.http = httpx.AsyncClient(base_url=self.root, timeout=120, trust_env=False)
        self.subscriptions = 0

    async def transport(self, method, path, headers, body):
        if path.startswith("/demonstrator/referee/"):
            # The referee is the demonstrator's scaffolding (FR-37), not the data server's: beside FROST it is
            # answered here, as the stand-in answers it.
            try:
                out = scoring.referee(path.rsplit("/", 1)[-1], json.loads(body or b"{}"))
                return 200, {"content-type": "application/json"}, json.dumps(out).encode()
            except (KeyError, TypeError, ValueError):  # KeyError first: it is a LookupError too
                return 400, {}, b""
            except LookupError:
                return 404, {}, b""
        try:
            r = await self.http.request(method, path, headers={k: v for k, v in headers.items()
                                                                if not k.startswith("x-tap")}, content=body)
        except httpx.HTTPError as e:
            raise csmodel.Unavailable(str(e))
        return r.status_code, {k.lower(): v for k, v in r.headers.items()}, r.content

    async def stream(self, topic, headers):
        auth = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
        user, _, pw = base64.b64decode(auth.split(" ", 1)[-1]).decode().partition(":")
        t = await Topic.open(*self.mqtt, user, pw, topic)
        if t.status == 0:
            raise csmodel.Unavailable("the broker does not answer")
        if t.status == 200:
            self.subscriptions += 1
        return t.status, t.chunks()

    def api(self, model_id: str, user: str) -> csmodel.Api:
        return csmodel.Api(model_id, self.transport, user, A.password_of(user), stream=self.stream)


class FrostImporter:
    """The CSV importer (§7) as a client of FROST: registers, lists the folder, imports on Task."""

    def __init__(self, conn: Connection, folder: Path, copy_db: str | None = None, rows: int = 0, log=print):
        self.conn, self.folder = conn, DirFolder(folder)
        self.api = conn.api("importer", ACCOUNT)
        self.copy_db, self.rows, self.log = copy_db, rows, log
        self.listing: list[dict] = []
        self.datasets: dict[str, dict] = {}
        self.subscribed = asyncio.Event()
        self.rate: dict | None = None
        self.task = None

    async def start(self, import_first: str | None = "MISSION_A_") -> None:
        api = self.api
        sid = await api.create_system({"uniqueId": UID, "label": "CSV importer", "assetType": "Equipment",
                                       "description": "Lists the data folder and imports its CSV files.",
                                       "definition": "http://www.w3.org/ns/sosa/System"}, project="importer")
        self.catalogue = await api.create_datastream(sid, {"name": "Archive catalogue", "outputName": "catalogue",
                                                           "schema": master("catalogue-record.json")})
        self.cs = await api.create_controlstream(sid, {"name": "Import a file", "inputName": "import",
                                                       "schema": master("controlstreams/import.json")})
        self.types = await api.schema(self.catalogue)
        self.task = asyncio.ensure_future(api.subscribe(self.cs, self._on_task, self._on_open))
        await asyncio.wait_for(self.subscribed.wait(), 20)
        await self.rescan()
        first = next((f for f in self.listing if import_first and f["file"].startswith(import_first)), None)
        if first is not None:
            await self.import_file(first)

    async def _on_open(self, closed=False):
        (self.subscribed.clear if closed else self.subscribed.set)()

    async def rescan(self):
        self.listing = await self.folder.list()
        imported = {d["file"]: d for d in self.datasets.values()}
        for f in self.listing:
            await self._publish(f, "imported" if f["file"] in imported else "not-imported", imported.get(f["file"]))

    async def _publish(self, f, status, ds=None, pct=None):
        named = ds is not None
        row = {"t": self.api.real(), "file": f["file"], "size": f["size"], "modified": f["modified"], "sha256": f["sha256"],
               "dataset": ds["id"] if named else "", "start": ds["start"] if named else None,
               "end": ds["end"] if named else None, "records": ds["records"] if named else 0,
               "status": status, "pct": pct if pct is not None else (100 if named else 0)}
        await self.api.publish(self.catalogue, row)

    async def _status(self, task_id, code, message=""):
        await self.api.command_status(self.cs, task_id, code, message)

    async def _on_task(self, cmd):
        asyncio.ensure_future(self._handle(cmd))

    async def _handle(self, cmd):
        p, tid = cmd["parameters"], cmd["id"]
        action, file = p.get("action"), str(p.get("file") or "").strip()
        try:
            if action == "rescan":
                await self._status(tid, "ACCEPTED")
                await self.rescan()
                await self._status(tid, "COMPLETED", f"{len(self.listing)} files listed")
                return
            entry = next((f for f in self.listing if f["file"] == file), None)
            if action != "import" or entry is None:
                await self._status(tid, "REJECTED", f"action {action!r} is not import or rescan" if action != "import"
                                   else f"unknown file {file!r}: not in the data folder")
                return
            await self._status(tid, "ACCEPTED")
            ds = await self.import_file(entry)
            await self._status(tid, "COMPLETED", f"imported as {ds['id']}")
        except Exception as e:  # noqa: BLE001 - reported as the Task's status
            await self._status(tid, "FAILED", f"{type(e).__name__}: {e}")

    async def import_file(self, entry) -> dict:
        api = self.api
        t0 = time.monotonic()
        await self._publish(entry, "importing", pct=0)
        parsed = dialect.parse(await self.folder.read(entry["file"]))
        n = min(len(parsed.t), self.rows) if self.rows else len(parsed.t)
        t = parsed.t[:n]  # Unix seconds, as csmodel's times are
        dsid = dataset_id(entry["file"], entry["sha256"])
        outs = []
        for s in SENSORS:
            names = [f for f in QUANTITIES if (s, f) in parsed.values]
            if names:
                sid = await api.find_system(f"{URN}sensor:{s}")
                key = await api.create_datastream(sid, {"name": f"{s.capitalize()} weather · {dsid}",
                                                        "outputName": f"weather__{dsid}",
                                                        "schema": weather_schema(names, s)})
                outs.append((key, Importer._columns(parsed, s, names)))
            if (s, "co2") in parsed.values:
                sid = await api.find_system(f"{URN}sensor:{s}:co2")
                key = await api.create_datastream(sid, {"name": f"{s.capitalize()} CO₂ · {dsid}",
                                                        "outputName": f"co2__{dsid}",
                                                        "schema": dict(master("co2-record.json"),
                                                                       label=f"{s.capitalize()} CO₂ record")})
                outs.append((key, Importer._columns(parsed, s, ["co2"])))
        written = 0
        for key, cols in outs:
            cols = {"t": t, **{k: v[:n] for k, v in cols.items()}}
            written += await (self._copy(key, cols) if self.copy_db else api.publish_many(key, cols))
        ds = {"id": dsid, "file": entry["file"], "start": float(t[0]), "end": float(t[-1]), "records": n}
        self.datasets[dsid] = ds
        await self._publish(entry, "imported", ds)  # through the API: MQTT tells the models
        secs = max(time.monotonic() - t0, 1e-6)
        self.rate = {"file": entry["file"], "observations": written, "seconds": round(secs, 2),
                     "observations_per_s": round(written / secs), "path": "COPY" if self.copy_db else "API"}
        self.log(f"importer: {self.rate}")
        return ds

    async def _copy(self, key: str, cols: dict) -> int:
        """The bulk path: rows COPYed into ``OBSERVATIONS`` with FROST's triggers off (``session_replication_role``
        needs a superuser), then the MultiDatastream's time extents set as the triggers would have."""
        types = await self.api.schema(key)
        kind, md = await self.api._id(key)
        assert kind == "MultiDatastreams", key
        fid = await self.api.feature()
        names = list(types)
        times = [csmodel.iso(x) for x in cols["t"]]
        rows = []
        for i, ts in enumerate(times):
            res = [csmodel._json_value(types[k], cols[k][i], csmodel.iso) for k in names]
            rows.append((ts, ts, ts, 2, json.dumps(res, allow_nan=False), fid, md))
        await asyncio.to_thread(_copy_rows, self.copy_db, md, rows)
        return len(rows)


def _copy_rows(db: str, md: int, rows: list) -> None:
    import psycopg

    with psycopg.connect(db) as con:
        cur = con.cursor()
        cur.execute("set local session_replication_role = replica")
        with cur.copy('COPY "OBSERVATIONS" ("PHENOMENON_TIME_START", "PHENOMENON_TIME_END", "RESULT_TIME", '
                      '"RESULT_TYPE", "RESULT_JSON", "FEATURE_ID", "MULTI_DATASTREAM_ID") FROM STDIN') as cp:
            for r in rows:
                cp.write_row(r)
        cur.execute('''update "MULTI_DATASTREAMS" m set "PHENOMENON_TIME_START" = x.s, "PHENOMENON_TIME_END" = x.e,
                       "RESULT_TIME_START" = x.rs, "RESULT_TIME_END" = x.re
                       from (select min("PHENOMENON_TIME_START") s,
                                    max(coalesce("PHENOMENON_TIME_END", "PHENOMENON_TIME_START")) e,
                                    min("RESULT_TIME") rs, max("RESULT_TIME") re
                             from "OBSERVATIONS" where "MULTI_DATASTREAM_ID" = %s) x where m."ID" = %s''', (md, md))


class FrostModels:
    """The core models, each under its own service account, straight to FROST (§10)."""

    def __init__(self, conn: Connection, classes=CORE):
        self.runners = []
        for cls in classes:
            m = cls()
            self.runners.append(csmodel.Runner(m, conn.api(m.id, f"svc-{m.id}")))

    def phases(self) -> dict:
        return {r.model.id: f"{r.phase}: {r.detail}" for r in self.runners}

    def live(self) -> bool:
        return all(r.phase == "live" for r in self.runners)

    async def run(self):
        while True:
            for r in self.runners:
                try:
                    await r.step()
                except Exception as e:  # noqa: BLE001 - a broken model never stops the others
                    r.phase, r.detail = "failed", f"{type(e).__name__}: {e}"
            await asyncio.sleep(0.2)


async def serve(root: str, folder: Path, copy_db: str | None, rows: int) -> None:
    conn = Connection(root)
    imp = FrostImporter(conn, folder, copy_db, rows)
    await imp.start()
    models = FrostModels(conn)
    await asyncio.gather(imp.task, models.run())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default="http://localhost:8080/FROST-Server")
    ap.add_argument("--folder", default=str(ROOT / "web" / "public" / "data" / "folder"))
    ap.add_argument("--copy", nargs="?", const=DB, default=None, help="the bulk path: COPY into this database")
    ap.add_argument("--rows", type=int, default=0, help="import only the first N rows of each file (0: all)")
    a = ap.parse_args()
    asyncio.run(serve(a.root, Path(a.folder), a.copy, a.rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
