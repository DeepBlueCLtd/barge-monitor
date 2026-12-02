# The SensorThings subset barge-monitor uses

The data server is **FROST-Server 2.8.3**, speaking the **OGC SensorThings API 1.1** (Part 1, Sensing,
and Part 2, Tasking) with FROST's MultiDatastream and Projects plugins (ADR 0011). Both stand-ins
(`backend/barge/`, `web/src/standin/`) serve exactly this subset, and the server-neutral contract suite
(`backend/contract_suite/`) checks it against each of them and against a stock FROST-Server (AT-32).
This document replaces `docs/v4-interfaces.md` §9 wherever the two differ.

## Paths

| Where | Service root |
|---|---|
| FROST-Server | `http://<host>:8080/FROST-Server/v1.1/` |
| The demonstrator, from the page (through the Service Worker relay) | `api/v1.1/` |
| The Python models, relative to the server root | `/v1.1/` |
| MQTT (FROST: port 1883, or WebSocket 9876) | topics as below |

The stand-ins emulate MQTT over HTTP: `GET /mqtt?topic=<topic>` answers a stream of NDJSON, one
message per line, with the same credentials as any request. The relay forwards only `api`.

## Entities

| Entity | Used for | Found by |
|---|---|---|
| **Thing** | the platform, each sensor, each CO₂ analyser, the importer, Models and each model, each model's `:restricted` Thing, each user's workspace, and the profile (`urn:x-barge:profile`) | `properties/uid`; its parent's uid in `properties/parent` (flat; clients build the tree) |
| **MultiDatastream** | a record: weather, CO₂, cleaned weather, summaries | `properties/outputName`; field names and kinds in `properties/fields`, in the result array's order |
| **Datastream** (JSON result) | a log: `catalogue`, `runs__<dataset>`, `status`, `data-of-interest` | `properties/outputName`; the result is an object, its members in `properties/resultSchema` |
| **Observation** | a reading or a log entry | read with `$resultFormat=dataArray`, `$select=phenomenonTime,result`; paged by `@iot.nextLink` |
| **Sensor** | how a stream's values are made; carries the stream's Projects | created with the stream |
| **ObservedProperty**, **FeatureOfInterest** | one per field; one feature for everything (a Thing has no Location) | created once |
| **TaskingCapability** | the importer's `import`; each model's settings; Analysis's restricted `clustering` | `properties/inputName`; parameters in `taskingParameters` (SWE Common) |
| **Task** | a request to a receiver | `POST TaskingCapabilities(n)/Tasks {taskingParameters}`, answered **201** at once |
| **Actuator** | carries the capability's Projects | created with the capability |
| **Project** (FROST plugin) | who may see what: an open Project and a private (CO₂) Project, one per workspace | see Permissions |

Not used: Locations, HistoricalLocations, Task feasibility, `PATCH`, `PUT` and `DELETE` (refused, 403).

### Writes

- `POST` always creates. A client looks a Thing or stream up by its uid or output name first
  (`$filter=properties/uid eq '…'`, `$orderby=id asc`, `$top=1`; the lowest id wins).
- Many observations go in one `POST CreateObservations` (in batches of 2,000).
- The importer's bulk path writes observations straight into FROST's PostgreSQL with `COPY`
  (`session_replication_role=replica`), then updates the streams' extents; it falls back to the API.
  The bulk path bypasses FROST's validation and MQTT, and ties the importer to FROST's table layout.

## Tasks and their status

A receiver (the importer, each model) subscribes to `v1.1/TaskingCapabilities(n)/Tasks` on MQTT
for each capability it owns. SensorThings has no Task status, so each receiver reports it as
observations on its own `status` Datastream: `result = {task, code, message}`, `code` one of
`ACCEPTED`, `EXECUTING`, `COMPLETED`, `FAILED`, `REJECTED`. The last report for a task is its outcome.
A client follows `v1.1/Datastreams(n)/Observations` on MQTT, or reads the stream with
`$filter=result/task eq <id>`.

FROST's Task carries no sender. So a request that only some users may make (Analysis clustering
over CO₂) goes to a capability on a Thing in the private Project; the open capability rejects a
request naming CO₂ ("a requested source is not available").

## Permissions

Every request and MQTT subscription needs Basic credentials (401 without). Global roles: `user`
(every account), `obspropcreate`, and `read` for the CO₂ service only. Within Projects: `read`,
`create`, `taskcreate`. A Thing belongs to Projects; its streams, observations, capabilities and
tasks follow it. A user outside every Project of a Thing finds it **absent**: not listed, and 404
by id. A new Sensor or Actuator must name a Project its account creates in.

## The profile

The Thing `urn:x-barge:profile` holds the declared profile (FR-41) in `properties.profile`, and
`properties.claimed` says whether the server claims it (true when absent, as on FROST, where
`configure.py` writes it). A stand-in claims it only while its offering meets it, so not until the
models have declared their outputs; unclaimed, the profile still names the per-dataset essentials a
client checks when it opens a dataset (FR-45).

## Deployment

`deploy/frost/docker-compose.yml` runs FROST-Server 2.8.3 on PostGIS 16; `configure.py` makes the
accounts, Projects and Things. Each non-default setting in `frost.env`, and why:

| Setting | Why |
|---|---|
| `plugins_multiDatastream_enable`, `plugins_actuation_enable` | records are MultiDatastreams; Tasking |
| `plugins_projects_enable`, `plugins_modelLoader_enable` | restricted data (Projects needs the model loader) |
| `auth_provider=…BasicAuthProvider`, `auth_allowAnonymousRead=false` | credentials on every request |
| `auth_role_read=user`, `auth_role_create=user` | otherwise the global `read` role bypasses Projects |
| `auth_mqtt_fineGrainedAuth=true` | otherwise MQTT delivers private Things and observations to every user |
| `maxTop=50000` | a record's hour in one page |
| `pluginprojects/sta1/security/secObservation.json` (mounted) | the stock rule joins Datastreams only and hides every MultiDatastream observation from Project-scoped users; ours joins both |

The database password and FROST's `admin/admin` are the image defaults: demo credentials only (FR-102).
