# ADR 0011: FROST-Server and the OGC SensorThings API replace OpenSensorHub

**Status:** accepted, 2026-12-01 (the owner). Supersedes ADR 0005 (OpenSensorHub as the data
server) and ADR 0010 (access control by OpenSensorHub); ADR 0001's interface is replaced by
SensorThings. The subset used is `docs/sta-subset.md`.

**Context.** OpenSensorHub's fragility (62 jars, Jetty 9.4 and Vaadin 8 past free support, a bus
factor of about one, the allow-list leak of D-348, the profile served without credentials, D-345)
weighed more with the owner than the Connected Systems capabilities we would lose, most of which
gave only theoretical benefits. A spike found FROST-Server handles the load with a healthy CVE
posture. A gate on stock FROST-Server 2.8.3 settled the open questions
(`docs/findings/FINDING-2026-12-01-frost-gate.md`).

**Decision.**

1. The data server is **FROST-Server 2.8.3**, configured, not modified (`deploy/frost/`); one
   security rule file of its Projects plugin is overridden.
2. Things are **flat**, with `properties.uid` and `properties.parent`.
3. Records are **MultiDatastreams**; logs (catalogue, runs, status, data of interest) are
   JSON-result **Datastreams**.
4. Settings and imports are **Tasks**, delivered to receivers over **MQTT**. Task status is
   reported as **observations on each receiver's `status` Datastream**.
5. Restricted data uses the **Projects plugin**: restricted Things are **absent** (404), not
   listed and refused. FR-93 returns to its 4.6 form; D-351's "titles known" no longer holds.
6. The importer writes observations in bulk with **`COPY`** into FROST's database; the API is the
   fallback.
7. The demonstrator's "Custom Components" opening keeps its subsystems, renamed to SensorThings
   terms (Tasking for Commands); Open Standards shows SensorThings, Open Source shows FROST-Server.

**Consequences.**

- AT-32 passes 16 of 16 `need` checks against stock FROST-Server (one `standin` check differs: FROST
  ignores an unknown query option rather than refusing it).
- The COPY path bypasses validation and MQTT and ties the importer to FROST's tables; a FROST
  upgrade must re-run AT-32.
- A Task carries no sender, so restriction of a request is by which capability it goes to.
- FROST's bus factor is also about one (Fraunhofer IOSB). Its licence is LGPL.
- The OSHConnect client (AT-05) is replaced by `frost_sta_client` (`sta_browse.py`).
