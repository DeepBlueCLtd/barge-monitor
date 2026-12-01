#!/usr/bin/env python3
"""AT-05: browse the CPython build of the server with an independent SensorThings client, with credentials.

``frost_sta_client`` is Fraunhofer IOSB's SensorThings API client for Python, written independently of this
repository. This script starts the server under uvicorn (mounted where FROST-Server is usually found,
/FROST-Server), then uses only that client to list the Things, their Datastreams and MultiDatastreams, read
observations of each, and list the TaskingCapabilities. It exits non-zero on any failure. Run it in its own
virtual environment: the client pins library versions of its own.

Usage: python backend/independent/sta_browse.py
"""
import itertools
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Mount  # noqa: E402

from barge.api import create_app  # noqa: E402
from barge.importer import default_folder  # noqa: E402
from barge.runtime import Runtime  # noqa: E402

USER, PASSWORD = "owner", "demo-owner"  # labelled demo credentials (PR-07)


def serve() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    # The data folder, when built (scripts/build_data_folder.py): Mission A is imported at startup (silent_import,
    # D-366), so its datastreams and the importer's catalogue are browsed too.
    rt = Runtime(local_models=True, folder=default_folder(), silent_import=True)
    while not (rt.server.ready and rt.local.live and rt.importer.subscribed):
        rt.tick()
    print(f"data folder: {'Mission A imported' if rt.importer.datasets else 'none built'}")
    app = Starlette(routes=[Mount("/FROST-Server", app=create_app(rt))])
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.05)
    return port


def main() -> int:
    import frost_sta_client as fsc

    port = serve()
    service = fsc.SensorThingsService(f"http://127.0.0.1:{port}/FROST-Server/v1.1",
                                      auth_handler=fsc.AuthHandler(username=USER, password=PASSWORD))
    failures = []
    things = list(service.things().query().top(1000).list())
    print(f"Things: {len(things)}")
    uids = {t.properties.get("uid") for t in things}
    for want in ("urn:x-barge:platform:barge", "urn:x-barge:sensor:bow", "urn:x-barge:importer", "urn:x-barge:profile"):
        if want not in uids:
            failures.append(f"Thing {want} not listed")
    read = 0
    for kind, dao in (("Datastreams", service.datastreams()), ("MultiDatastreams", service.multi_datastreams())):
        streams = list(dao.query().top(1000).list())
        print(f"{kind}: {len(streams)}")
        for ds in streams:
            name = (ds.properties or {}).get("outputName", ds.name)
            try:
                obs = list(itertools.islice(ds.get_observations().query().top(3).list(), 3))  # the list pages on and on
            except Exception as e:  # noqa: BLE001 - reported, then the next one
                failures.append(f"{kind} {name}: observations: {type(e).__name__}: {e}")
                continue
            read += 1
            if obs:
                print(f"  {name}: {obs[0].phenomenon_time} {str(obs[0].result)[:60]}")
    caps = list(service.tasking_capabilities().query().top(1000).list())
    print(f"TaskingCapabilities: {[c.name for c in caps]}")
    if not caps:
        failures.append("no TaskingCapability listed")
    if not read:
        failures.append("no datastream could be read")
    for f in failures:
        print("FAIL", f)
    print("OK" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
