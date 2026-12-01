# FINDING 2026-12-01: the gate on stock FROST-Server 2.8.3

Run against `fraunhoferiosb/frost-server:2.8.3` and `postgis/postgis:16-3.4` in Docker, before the
migration (ADR 0011). Each question the migration plan left open, and what was found.

| Question | Found |
|---|---|
| Do Projects hide restricted Things over HTTP? | **Yes**, but only with `auth_role_read=user` and `auth_role_create=user` (a login role every account holds). Otherwise the global `read` role bypasses Projects. Project roles: `read`, `taskcreate`, `create`. |
| Can a Project-scoped user read MultiDatastream observations? | **Not with the stock rule**: `secObservation` joins Datastreams only, so every MultiDatastream observation is hidden. Fixed by overriding `pluginprojects/sta1/security/secObservation.json` (a LEFT JOIN on both, `coalesce` of the Thing id), mounted by `deploy/frost/docker-compose.yml`. |
| Does MQTT respect Projects? | **Only with `auth_mqtt_fineGrainedAuth=true`**; otherwise every user receives private Things and observations. With it, delivered topics carry a `<userKey>/` prefix. |
| Do Quantity and Category fields round-trip in a MultiDatastream? | **Yes.** A FeatureOfInterest is needed when the Thing has no Location. |
| Does a Task reach an MQTT subscriber? | **Yes**, but it carries **no sender**: a request only some users may make goes to a capability in the private Project. |
| How fast is the bulk path? | `COPY` with `session_replication_role=replica`: 200,000 MultiDatastream rows in 2.07 s; the extents update in 0.08 s. A catalogue observation posted through the API still notifies MQTT. In AT-32, Mission A (345,600 observations) imported in 7.1 s (48,000/s). |

AT-32 after the migration (`backend/independent/at32-frost-results.json`): 16 of 16 `need` checks
pass; 2 of 3 `standin` checks (FROST answers an unknown query option with 200, not 400). The three
core models went live in 30.6 s.
