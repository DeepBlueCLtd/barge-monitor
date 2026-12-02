# Independent clients and servers

`sta_browse.py` (AT-05) browses the server with FROST's own Python client, `frost_sta_client`.
`at32_frost.py` (AT-32) runs the contract suite straight against a stock FROST-Server 2.8.3
configured by `deploy/frost/` (ADR 0011, `docs/sta-subset.md`).

## Running AT-32

    docker compose -f deploy/frost/docker-compose.yml up -d
    python scripts/build_data_folder.py
    pip install paho-mqtt==2.2.0 "psycopg[binary]==3.3.9"
    python backend/independent/at32_frost.py --copy --json at32-frost-results.json

`--copy` imports through the bulk path (COPY into FROST's database); without it, through the API.
The `at32` workflow does the same on demand. The OpenSensorHub harness (`at32_osh.py`,
`osh_server.py`, `oshconnect_browse.py`) was removed with ADR 0011; read it at commit `183759f`.
