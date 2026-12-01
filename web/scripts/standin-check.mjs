#!/usr/bin/env node
// Checks the JavaScript stand-in over real HTTP, against the Node harness
// (standin-server.mjs), for the behaviour of docs/v4-interfaces.md §9.1-§9.3:
// the server-neutral contract (PR-04) as the Python suite has it
// (backend/contract_suite/suite.py), as a configured FROST-Server answers it
// (docs/sta-subset.md): SensorThings API 1.1 under /v1.1, the Projects plugin's
// permissions, Tasks published on MQTT (emulated over HTTP at /mqtt?topic=…).
//
// Usage: node web/scripts/standin-check.mjs [--port N] [--folder DIR]
// Exits non-zero if any check fails.
import { spawn } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);
const opt = (n, d) => (argv.includes(`--${n}`) ? argv[argv.indexOf(`--${n}`) + 1] : d);
const port = Number(opt('port', String(20000 + Math.floor(Math.random() * 20000))));
const B = `http://127.0.0.1:${port}`;
const HOLD_S = 1;

const extra = ['--mission-a', ...(argv.includes('--folder') ? ['--folder', opt('folder')] : [])];
const child = spawn(process.execPath, [join(here, 'standin-server.mjs'), '--port', String(port), '--hold', String(HOLD_S), ...extra],
  { stdio: ['pipe', 'pipe', 'inherit'] });
await new Promise((res, rej) => {
  child.stdout.on('data', (b) => String(b).includes('READY') && res());
  child.on('exit', (c) => rej(new Error(`harness exited ${c}`)));
});
const control = (action, arg) => new Promise((res) => {
  const on = (b) => {
    const line = String(b).split('\n').find((l) => l.startsWith('STATE ') || l.startsWith('ERROR '));
    if (line) {
      child.stdout.off('data', on);
      res(line);
    }
  };
  child.stdout.on('data', on);
  child.stdin.write(JSON.stringify({ action, arg }) + '\n');
});

const DEMO = { owner: 'demo-owner', friend: 'demo-friend', analyst: 'demo-analyst', 'svc-importer': 'svc-demo', 'svc-new-model-2': 'svc-demo' };
const auth = (u) => 'Basic ' + Buffer.from(`${u}:${DEMO[u] ?? 'wrong'}`).toString('base64');
const URN = 'urn:x-barge:';
const V = '/v1.1';
const DEF = 'https://deepbluecltd.github.io/barge-monitor/def/';
const OM = 'http://www.opengis.net/def/observationType/OGC-OM/2.0/';
let failures = 0;
let passes = 0;
function check(ok, what, detail = '') {
  if (ok) passes++;
  else failures++;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${what}${!ok && detail ? `  -- ${detail}` : ''}`);
}

/** One request; `user` null sends no credentials. */
async function req(method, path, { user = 'owner', body, headers = {} } = {}) {
  const h = { ...headers };
  if (user) h.authorization = auth(user);
  if (body !== undefined) h['content-type'] = 'application/json';
  const r = await fetch(B + path, { method, headers: h, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await r.text();
  let json = null;
  try { json = JSON.parse(text); } catch { /* not JSON */ }
  return { status: r.status, headers: r.headers, text, json };
}
const get = (p, user = 'owner') => req('GET', p, { user });
const post = (p, body, user = 'owner') => req('POST', p, { user, body });
const q = (o) => '?' + new URLSearchParams(o).toString();
const idOf = (loc) => Number(loc.slice(loc.lastIndexOf('(') + 1, -1));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** uid -> Thing id, as `user` sees them (the lowest id wins). */
async function things(user = 'owner') {
  const r = await get(`${V}/Things${q({ $top: '1000', $orderby: 'id desc' })}`, user);
  return new Map((r.json?.value ?? []).map((t) => [t.properties.uid, t['@iot.id']]));
}
async function projectsOf(tid, user) {
  return (await get(`${V}/Things(${tid})/Projects`, user)).json.value.map((p) => ({ '@iot.id': p['@iot.id'] }));
}
const sensor = (projects) => ({ name: 'check', description: 'check', encodingType: 'text/plain', metadata: 'check', Projects: projects });
const mdBody = (out, projects, uom = '1') => ({ name: out, description: out, observationType: OM + 'OM_ComplexObservation',
  multiObservationDataTypes: [OM + 'OM_Measurement'], unitOfMeasurements: [{ name: uom, symbol: uom, definition: 'ucum:' + uom }],
  ObservedProperties: [{ name: 'x', definition: DEF + 'x', description: 'X' }], Sensor: sensor(projects),
  properties: { outputName: out, fields: [{ type: 'Quantity', name: 'x', label: 'X', definition: DEF + 'x', uom: { code: uom } }] } });

/** An MQTT topic over /mqtt: the messages published on it, as they come. */
async function subscribe(topic, user) {
  const ctl = new AbortController();
  const r = await fetch(`${B}/mqtt${q({ topic })}`, { headers: user ? { authorization: auth(user) } : {}, signal: ctl.signal });
  const got = [];
  let read = 0;
  let wake = null;
  let ended = false;
  if (r.status === 200) {
    void (async () => {
      const dec = new TextDecoder();
      let buf = '';
      try {
        for await (const chunk of r.body) {
          buf += dec.decode(chunk, { stream: true });
          let i;
          while ((i = buf.indexOf('\n')) >= 0) {
            const line = buf.slice(0, i).trim();
            buf = buf.slice(i + 1);
            if (line) got.push(JSON.parse(line));
            wake?.();
          }
        }
      } catch { /* aborted */ }
      ended = true;
      wake?.();
    })();
  }
  return {
    status: r.status, got,
    get ended() { return ended; },
    /** The next message not yet read, waiting up to `ms` for it. */
    async next(ms = 5000) {
      const t = Date.now();
      while (got.length === read && !ended && Date.now() - t < ms) await new Promise((res) => { wake = res; setTimeout(res, 100); });
      return read < got.length ? got[read++] : null;
    },
    close: () => ctl.abort(),
  };
}

try {
  // --- authentication (§9.3, AT-49) ---------------------------------------------------------------
  for (const p of [V, `${V}/Things`, `${V}/MultiDatastreams`]) {
    const r = await get(p, null);
    check(r.status === 401 && (r.headers.get('content-type') ?? '').startsWith('text/html'), `${p} without credentials: 401, an HTML page`, String(r.status));
    check((r.headers.get('www-authenticate') ?? '').toLowerCase().startsWith('basic'), `${p}: WWW-Authenticate: Basic, as FROST`);
    check((await get(p, 'nobody')).status === 401, `${p} with a wrong password: 401`);
  }
  const root = await get(V);
  check(root.status === 200 && root.json.value.some((e) => e.name === 'Things'), 'the service root with credentials');
  const conf = root.json.serverSettings?.conformance ?? [];
  check(conf.some((c) => c.includes('iot_tasking')) && conf.some((c) => c.includes('create-observations-via-mqtt') || c.includes('mqtt')), 'the service root claims Tasking and MQTT', JSON.stringify(conf).slice(0, 200));
  check(!root.headers.get('x-server-instance') && !root.headers.get('etag'), 'no instance identifier');

  // --- discovery (§9.1): flat Things, properties/uid and properties/parent ------------------------------
  const sy = await things();
  for (const u of ['platform:barge', 'sensor:bow', 'sensor:stern', 'sensor:bow:co2', 'sensor:stern:co2', 'process:models', 'process:data-cleanse',
    'process:summaries', 'process:analysis', 'workspace:owner', 'importer', 'profile']) check(sy.has(URN + u), `discovery finds ${u}`);
  const bowT = (await get(`${V}/Things(${sy.get(URN + 'sensor:bow')})`)).json;
  check(bowT.properties.parent === URN + 'platform:barge', 'a Thing names its parent in properties/parent');
  const byUid = (await get(`${V}/Things${q({ $filter: `properties/uid eq '${URN}sensor:stern'` })}`)).json.value;
  check(byUid.length === 1 && byUid[0]['@iot.id'] === sy.get(URN + 'sensor:stern'), '$filter on properties/uid');
  let prof = null;
  for (let i = 0; i < 100 && !prof?.properties?.profile; i++) { // claimed once the models have declared Mission A's outputs
    prof = (await get(`${V}/Things(${sy.get(URN + 'profile')})`)).json;
    if (!prof?.properties?.profile) await sleep(100);
  }
  check(prof.properties?.profile?.essentials?.length > 0, 'the profile is a Thing\'s properties/profile', JSON.stringify(prof).slice(0, 300));

  // --- observations (§9.1): dataArray, $top, @iot.nextLink -------------------------------------------
  const bow = sy.get(URN + 'sensor:bow');
  const weather = (await get(`${V}/Things(${bow})/MultiDatastreams`)).json.value.find((d) => d.properties.outputName.startsWith('weather__'));
  const start = weather.phenomenonTime.split('/')[0];
  const obsPath = `${V}/MultiDatastreams(${weather['@iot.id']})/Observations`;
  const page = (await get(obsPath + q({ $resultFormat: 'dataArray', $orderby: 'phenomenonTime asc', $top: '20' }))).json;
  const rows = page.value[0].dataArray;
  check(rows.length === 20 && page.value[0].components.includes('result'), 'dataArray observations');
  const first = Object.fromEntries(page.value[0].components.map((c, i) => [c, rows[0][i]]));
  check(String(first.phenomenonTime).startsWith(start) && Array.isArray(first.result) && first.result.length === weather.properties.fields.length,
    'from the start, each result an array in its fields\' order', JSON.stringify(first));
  check(typeof page['@iot.nextLink'] === 'string', 'a page that is not the last links the next');
  const skip = (await get(obsPath + q({ $resultFormat: 'dataArray', $orderby: 'phenomenonTime asc', $top: '10', $skip: '10' }))).json.value[0].dataArray;
  check(JSON.stringify(skip) === JSON.stringify(rows.slice(10)), '$skip pages');

  // --- a model registers (FR-28): POST always creates; a client looks up first --------------------------
  const user = 'svc-new-model-2';
  const pid = (await get(`${V}/Projects${q({ $filter: "name eq 'model-new-model-2'" })}`, user)).json.value[0]['@iot.id'];
  const thing = { name: 'New model 2', description: 'check', properties: { uid: URN + 'process:new-model-2', parent: URN + 'process:models' }, Projects: [{ '@iot.id': pid }] };
  const t1 = await post(`${V}/Things`, thing, user);
  const t2 = await post(`${V}/Things`, thing, user);
  check(t1.status === 201 && t2.status === 201 && t1.headers.get('location') !== t2.headers.get('location'), 'POST creates every time (AT-29): clients look up first');
  const sid = idOf(t1.headers.get('location'));
  check((await post(`${V}/Things`, { ...thing, Projects: [] }, user)).status === 403, 'a Thing with no Project this account creates in: 403');
  const projects = await projectsOf(sid, user);
  const d1 = await post(`${V}/Things(${sid})/MultiDatastreams`, mdBody('check', projects), user);
  check(d1.status === 201, 'a MultiDatastream with its Sensor in the Thing\'s Projects', d1.text);
  check((await post(`${V}/Things(${sid})/MultiDatastreams`, mdBody('check2', []), user)).status === 403, 'a Sensor with no Projects: 403');
  const md = idOf(d1.headers.get('location'));
  const fid = (await get(`${V}/FeaturesOfInterest${q({ $filter: `properties/uid eq '${URN}feature:barge'` })}`, user)).json.value[0]['@iot.id'];
  const one = await post(`${V}/MultiDatastreams(${md})/Observations`, { phenomenonTime: '2031-04-07T00:00:00Z', result: [1.5], FeatureOfInterest: { '@iot.id': fid } }, user);
  check(one.status === 201, 'one observation per POST', one.text);
  const many = await post(`${V}/CreateObservations`, [{ MultiDatastream: { '@iot.id': md }, components: ['phenomenonTime', 'result', 'FeatureOfInterest/id'],
    dataArray: [['2031-04-07T00:00:01Z', [null], fid], ['2031-04-07T00:00:02Z', [2], fid]] }], user);
  check(many.status === 201 && many.json.length === 2 && many.json.every((x) => x !== 'error'), 'many in one CreateObservations', many.text);
  const back = (await get(`${V}/MultiDatastreams(${md})/Observations${q({ $resultFormat: 'dataArray', $orderby: 'phenomenonTime asc' })}`, user)).json.value[0].dataArray;
  check(JSON.stringify(back.map((r) => r[r.length - 1])) === '[[1.5],[null],[2]]' || JSON.stringify(back.map((r) => r[1])) === '[[1.5],[null],[2]]', 'a missing value is null', JSON.stringify(back));

  // --- PUT, PATCH, DELETE: refused (§9.1) ------------------------------------------------------------
  for (const [m, p, u] of [['PATCH', `${V}/Things(${bow})`, 'owner'], ['DELETE', `${V}/Things(${bow})`, 'owner'], ['PUT', `${V}/Things(${sid})`, user],
    ['DELETE', `${V}/MultiDatastreams(${md})`, user]]) {
    check((await req(m, p, { user: u, body: m === 'DELETE' ? undefined : {} })).status === 403, `${m} ${p.split('/')[2]}: 403`);
  }
  check((await get(`${V}/MultiDatastreams(${md})`)).status === 200 && (await get(`${V}/Things(${bow})`)).status === 200, 'nothing was removed');

  // --- permissions (§9.3): the Projects plugin -------------------------------------------------------
  const analyser = sy.get(URN + 'sensor:bow:co2');
  const fsy = await things('friend');
  check(!fsy.has(URN + 'sensor:bow:co2') && !fsy.has(URN + 'workspace:owner'), 'the friend does not find the CO₂ analyser or another workspace');
  check((await get(`${V}/Things(${analyser})`, 'friend')).status === 404, 'a restricted Thing is absent to the friend (404)');
  check((await get(`${V}/Things(${analyser})`, 'analyst')).status === 200, 'and there for the analyst');
  check((await post(`${V}/Things(${bow})/MultiDatastreams`, mdBody('x', await projectsOf(bow, 'friend')), 'friend')).status === 403, 'a user creates nothing under a sensor');
  const ws = fsy.get(URN + 'workspace:friend');
  check((await post(`${V}/Things(${ws})/MultiDatastreams`, mdBody('mine', await projectsOf(ws, 'friend')), 'friend')).status === 201, 'a user creates under its own workspace');
  check((await post(`${V}/MultiDatastreams(${md})/Observations`, { phenomenonTime: '2031-04-07T00:00:09Z', result: [1], FeatureOfInterest: { '@iot.id': fid } }, 'owner')).status === 403,
    'the owner appends nothing to a model\'s datastream');
  const co2md = (await get(`${V}/Things(${analyser})/MultiDatastreams`)).json.value[0];
  const co2obs = `${V}/MultiDatastreams(${co2md['@iot.id']})/Observations${q({ $top: '1' })}`;
  check((await get(co2obs, 'friend')).status === 404, 'the friend reads no CO₂ observations');
  await control('set-role', { user: 'friend', role: 'viewer-emissions' });
  check((await get(co2obs, 'friend')).status === 200, 'a role change takes effect on the next request (FR-116)');
  await control('set-role', { user: 'friend', role: 'viewer' });
  check((await get(co2obs, 'friend')).status === 404, 'and back');

  // --- Tasks over MQTT (§9.2) -------------------------------------------------------------------------
  const params = { type: 'DataRecord', name: 'record', label: 'Check', fields: [{ type: 'Quantity', name: 'level', label: 'Level', definition: DEF + 'level',
    uom: { code: '1' }, constraint: { type: 'AllowedValues', intervals: [[1, 10]] } }] };
  const capR = await post(`${V}/Things(${sid})/TaskingCapabilities`, { name: 'Check', description: 'check', taskingParameters: params, properties: { inputName: 'check' },
    Actuator: { name: 'check', description: 'check', encodingType: 'text/plain', metadata: 'check', Projects: projects } }, user);
  check(capR.status === 201, 'a TaskingCapability with its Actuator', capR.text);
  const cap = idOf(capR.headers.get('location'));
  const topic = `v1.1/TaskingCapabilities(${cap})/Tasks`;
  check((await subscribe(topic, null)).status === 401, 'an MQTT subscription needs credentials');
  check((await subscribe('v1.1/Nonsense', user)).status === 400, 'an unknown topic is refused');
  const sub = await subscribe(topic, user);
  check(sub.status === 200, 'the receiver subscribes to its capability\'s Tasks topic');
  const t0 = Date.now();
  const task = await post(`${V}/TaskingCapabilities(${cap})/Tasks`, { taskingParameters: { level: 3 } });
  check(task.status === 201 && Date.now() - t0 < 1000, 'a Task\'s POST answers 201 at once');
  const msg = await sub.next();
  check(msg?.taskingParameters?.level === 3 && msg['@iot.id'] === idOf(task.headers.get('location')), 'the Task is published on the topic', JSON.stringify(msg));
  check(!('sender' in (msg ?? {})), 'a Task carries no sender');
  await control('restart-server');
  await sub.next(5000);
  check(sub.ended, 'a restart ends the subscription (the receiver resubscribes, AT-38)');
  sub.close();

  // --- the core models are subscribed and take commands -------------------------------------------------
  for (let i = 0; i < 100 && (await fetch(B + V, { headers: { authorization: auth('owner') } }).then((r) => r.status, () => 0)) !== 200; i++) await sleep(100);
  const sy2 = await things();
  const dcCap = (await get(`${V}/Things(${sy2.get(URN + 'process:data-cleanse')})/TaskingCapabilities`)).json.value[0];
  const status = (await get(`${V}/Things(${sy2.get(URN + 'process:data-cleanse')})/Datastreams${q({ $filter: "properties/outputName eq 'status'" })}`)).json.value[0];
  const outcome = async (id, final = ['COMPLETED', 'FAILED', 'REJECTED'], path = `${V}/Datastreams(${status['@iot.id']})/Observations`) => {
    for (let i = 0; i < 100; i++) {
      const rs = (await get(path + q({ $filter: `result/task eq ${id}`, $orderby: 'id asc' }))).json?.value?.map((o) => o.result) ?? [];
      if (rs.length && final.includes(rs[rs.length - 1].code)) return rs;
      await sleep(200);
    }
    return null;
  };
  let rej = null;
  for (let i = 0; i < 10 && !rej; i++) { // the models resubscribe after the restart
    const t = await post(`${V}/TaskingCapabilities(${dcCap['@iot.id']})/Tasks`, { taskingParameters: { spike_threshold: 40 } });
    rej = await outcome(idOf(t.headers.get('location')));
  }
  const last = rej?.[rej.length - 1];
  check(last?.code === 'REJECTED' && /spike_threshold/.test(last.message ?? ''), 'Data cleanse, subscribed again, rejects a bound naming it (FR-27)', JSON.stringify(rej));

  // --- the CSV importer (interfaces §7), when the harness has the data folder -------------------------
  const imp = sy2.get(URN + 'importer');
  check(!!imp, 'the importer registers its Thing (urn:x-barge:importer)');
  const catDs = (await get(`${V}/Things(${imp})/Datastreams${q({ $filter: "properties/outputName eq 'catalogue'" })}`)).json.value[0];
  const fold = async () => {
    const latest = new Map();
    let path = `${V}/Datastreams(${catDs['@iot.id']})/Observations${q({ $orderby: 'id asc', $top: '50000' })}`;
    while (path) {
      const doc = (await get(path)).json;
      for (const o of doc.value) latest.set(o.result.file, o.result);
      const nxt = doc['@iot.nextLink'];
      path = nxt ? nxt.slice(nxt.indexOf(V + '/')) : null;
    }
    return latest;
  };
  const cat = await fold();
  if (!cat.size) console.log('SKIP  the importer: the harness has no data folder (scripts/build_data_folder.py)');
  else {
    const A = 'MISSION_A_20310407.csv';
    const Cf = 'MISSION_C_20310421.csv';
    check(cat.size === 4 && cat.get(A)?.status === 'imported' && cat.get(A)?.records === 86400, 'the catalogue lists four files, Mission A imported silently');
    check([...cat.values()].filter((r) => r.file !== A).every((r) => r.status === 'not-imported' && r.records === 0 && !r.dataset), 'the others not imported, records 0 (D-197)');
    const icap = (await get(`${V}/Things(${imp})/TaskingCapabilities`)).json.value.find((c) => c.properties.inputName === 'import');
    const istatus = (await get(`${V}/Things(${imp})/Datastreams${q({ $filter: "properties/outputName eq 'status'" })}`)).json.value[0];
    const send = async (taskingParameters) => idOf((await post(`${V}/TaskingCapabilities(${icap['@iot.id']})/Tasks`, { taskingParameters })).headers.get('location'));
    const settle = (id) => outcome(id, undefined, `${V}/Datastreams(${istatus['@iot.id']})/Observations`);
    check((await settle(await send({ action: 'import', file: 'NO_SUCH.csv' })))?.pop()?.code === 'REJECTED', 'an unknown file is REJECTED');
    const codes = (await settle(await send({ action: 'import', file: Cf })))?.map((r) => r.code);
    check(codes?.join(',') === ['ACCEPTED', ...Array(10).fill('EXECUTING'), 'COMPLETED'].join(','), 'import: ACCEPTED, EXECUTING every 10 %, COMPLETED', String(codes));
    const c = (await fold()).get(Cf);
    check(c?.status === 'imported' && c.records === 43200 && /^mission-c-20310421-[0-9a-f]{8}$/.test(c.dataset), 'Mission C imported as <slug>-<h8>');
    const mds = async (uid, u = 'owner') => (await get(`${V}/Things(${sy2.get(URN + uid)})/MultiDatastreams${q({ $top: '1000' })}`, u)).json?.value ?? [];
    const stern = (await mds('sensor:stern')).find((d) => d.properties.outputName === `weather__${c.dataset}`);
    const fields = stern.properties.fields.map((f) => f.name);
    check(!fields.includes('apparent_wind_speed') && fields.includes('air_temperature'), 'its stern record has no apparent wind speed (FR-21)');
    const co2ds = (await mds('sensor:stern:co2')).find((d) => d.properties.outputName === `co2__${c.dataset}`);
    const p = `${V}/MultiDatastreams(${co2ds['@iot.id']})/Observations${q({ $top: '1' })}`;
    check((await get(p, 'friend')).status === 404 && (await get(p)).status === 200, 'its CO₂ datastream: absent for the friend, read by the owner (FR-93)');
  }
} catch (e) {
  failures++;
  console.log(`FAIL  ${e?.stack ?? e}`);
} finally {
  child.kill();
}
console.log(`\n${passes} passed, ${failures} failed`);
process.exit(failures ? 1 : 0);
