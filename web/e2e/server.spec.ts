import { expect, Page, test } from '@playwright/test';
import { BACKENDS } from './site';
import { auth, idOf, q, things, URN, V } from './sta';

// The server behaves as a configured FROST-Server (docs/v4-interfaces.md §9.1-§9.3, docs/sta-subset.md), proved in
// the browser, through the relay, in both back ends: the JavaScript stand-in and the Python back end in Pyodide.
// Every request here is a fetch made by the page, so it goes through the Service Worker relay to the back-end worker,
// as the display client's do.
const SLOW_MS = 180_000;
const DEF = 'https://deepbluecltd.github.io/barge-monitor/def/';
const OM = 'http://www.opengis.net/def/observationType/OGC-OM/2.0/';

interface Answer {
  status: number;
  headers: Record<string, string>;
  text: string;
}

/** One request through the relay, as `user` (none: no credentials). */
async function call(page: Page, method: string, path: string, user: string | null, body?: unknown): Promise<Answer> {
  const a = user ? auth(user) : null;
  return page.evaluate(async ({ method, path, a, body }) => {
    const headers: Record<string, string> = {};
    if (a) headers.authorization = a;
    if (body !== undefined) headers['content-type'] = 'application/json';
    const r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    const h: Record<string, string> = {};
    r.headers.forEach((v, k) => (h[k] = v));
    return { status: r.status, headers: h, text: await r.text() };
  }, { method, path, a, body });
}

const json = (a: Answer) => JSON.parse(a.text);

async function projectsOf(page: Page, tid: number, user: string) {
  return json(await call(page, 'GET', `${V}Things(${tid})/Projects`, user)).value.map((p: any) => ({ '@iot.id': p['@iot.id'] }));
}

const sensor = (projects: unknown[]) => ({ name: 'e2e', description: 'e2e', encodingType: 'text/plain', metadata: 'e2e', Projects: projects });

for (const backend of BACKENDS) {
  test.describe(`the server as FROST-Server, ${backend === 'python' ? 'Python in Pyodide' : 'JavaScript stand-in'}`, () => {
    test.describe.configure({ mode: 'serial' });
    let page: Page;

    test.beforeAll(async ({ browser }, info) => {
      const context = await browser.newContext({ baseURL: info.project.use.baseURL, viewport: { width: 1920, height: 1080 } });
      page = await context.newPage();
      await page.goto(`demo/?mission-a&backend=${backend}`);
      await expect(page.getByTestId('flowchart')).toBeVisible({ timeout: SLOW_MS });
      await expect(page.getByTestId('backend-state')).toHaveText(backend === 'python' ? 'Python' : 'JavaScript stand-in');
      // In Python mode the models start in their own workers after the server: wait until they have registered (FR-28).
      // While a server starts it refuses connections (§9.1), so a failed fetch is a reason to poll again, not a failure.
      await expect.poll(async () => {
        try {
          return (await things(page)).has(URN + 'process:analysis');
        } catch {
          return false;
        }
      }, { timeout: SLOW_MS, intervals: [1000] }).toBe(true);
    });

    test.afterAll(async () => {
      await page.context().close();
    });

    test('401 without credentials, an HTML page, and no browser login dialog (AT-49, FR-97, D-226)', async () => {
      for (const path of ['api/v1.1', `${V}Things`, `${V}MultiDatastreams`]) {
        const a = await call(page, 'GET', path, null);
        expect(a.status, path).toBe(401);
        expect(a.headers['content-type'], path).toMatch(/^text\/html/);
        expect(a.text).toContain('401');
        expect(a.headers['www-authenticate'], `${path}: the relay drops the challenge`).toBeUndefined();
      }
      expect((await call(page, 'GET', 'api/v1.1', 'owner')).status).toBe(200);
      const bad = await page.evaluate(async () => (await fetch('api/v1.1', { headers: { authorization: 'Basic ' + btoa('owner:wrong') } })).status);
      expect(bad).toBe(401);
      // A top-level navigation to the API without credentials: the 401 page, never the browser's own dialog,
      // because no WWW-Authenticate reaches the browser.
      const nav = await page.context().newPage();
      let dialog = false;
      nav.on('dialog', async (d) => {
        dialog = true;
        await d.dismiss();
      });
      const res = await nav.goto('demo/api/v1.1/Things');
      expect(res!.status()).toBe(401);
      expect(await res!.headerValue('www-authenticate')).toBeNull();
      await expect(nav.locator('body')).toContainText('401');
      expect(dialog).toBe(false);
      await nav.close();
    });

    test('discovery: flat Things found by properties/uid, each naming its parent (§9.1)', async () => {
      const all = await things(page);
      for (const uid of ['platform:barge', 'sensor:bow', 'sensor:stern', 'sensor:bow:co2', 'process:models', 'process:data-cleanse',
        'workspace:owner', 'importer', 'profile']) {
        expect(all.has(URN + uid), uid).toBe(true);
      }
      const bow = json(await call(page, 'GET', `${V}Things(${all.get(URN + 'sensor:bow')})`, 'owner'));
      expect(bow.properties.parent).toBe(URN + 'platform:barge');
      const one = json(await call(page, 'GET', `${V}Things${q({ $filter: `properties/uid eq '${URN}sensor:stern'` })}`, 'owner')).value;
      expect(one.map((t: any) => t['@iot.id'])).toEqual([all.get(URN + 'sensor:stern')]);
      const profile = json(await call(page, 'GET', `${V}Things(${all.get(URN + 'profile')})`, 'owner'));
      expect(profile.properties.profile.essentials.length).toBeGreaterThan(0); // the declared profile is a Thing's (FR-41)
    });

    test('a CO₂ datastream is absent to the friend, read by the owner; another user\'s workspace is absent too (FR-93, AT-52, AT-55)', async () => {
      const sy = await things(page);
      const analyser = sy.get(URN + 'sensor:bow:co2')!;
      // A CO₂ MultiDatastream, made as the importer makes them (§7): under the analyser, by its service account, its
      // Sensor in the analyser's Projects (the Projects plugin's rule for a new Sensor).
      const made = await call(page, 'POST', `${V}Things(${analyser})/MultiDatastreams`, 'svc-importer', {
        name: 'Bow CO₂ (e2e)', description: 'e2e', observationType: OM + 'OM_ComplexObservation', multiObservationDataTypes: [OM + 'OM_Measurement'],
        unitOfMeasurements: [{ name: '[ppm]', symbol: '[ppm]', definition: 'ucum:[ppm]' }],
        ObservedProperties: [{ name: 'co2', definition: DEF + 'co2', description: 'CO₂' }],
        Sensor: sensor(await projectsOf(page, analyser, 'svc-importer')),
        properties: { outputName: 'co2__e2e', fields: [{ type: 'Quantity', name: 'co2', label: 'CO₂', definition: DEF + 'co2', uom: { code: '[ppm]' } }] },
      });
      expect(made.status, made.text).toBe(201);
      const md = idOf(made.headers.location);
      const foi = json(await call(page, 'GET', `${V}FeaturesOfInterest?$top=1`, 'svc-importer')).value[0]['@iot.id'];
      expect((await call(page, 'POST', `${V}MultiDatastreams(${md})/Observations`, 'svc-importer',
        { phenomenonTime: '2031-04-07T00:00:00Z', result: [431], FeatureOfInterest: { '@iot.id': foi } })).status).toBe(201);
      // Absent for the friend: not listed, and 404 by its identifier (the Projects plugin) ...
      expect((await things(page, 'friend')).has(URN + 'sensor:bow:co2')).toBe(false);
      const listed = json(await call(page, 'GET', `${V}MultiDatastreams?$top=1000`, 'friend')).value.map((d: any) => d['@iot.id']);
      expect(listed).not.toContain(md);
      for (const path of [`${V}Things(${analyser})`, `${V}MultiDatastreams(${md})`, `${V}MultiDatastreams(${md})/Observations`]) {
        expect((await call(page, 'GET', path, 'friend')).status, `friend ${path}`).toBe(404);
        expect((await call(page, 'GET', path, 'owner')).status, `owner ${path}`).toBe(200);
        expect((await call(page, 'GET', path, 'analyst')).status, `analyst ${path}`).toBe(200);
      }
      const rows = json(await call(page, 'GET', `${V}MultiDatastreams(${md})/Observations${q({ $resultFormat: 'dataArray', $select: 'phenomenonTime,result' })}`, 'owner'));
      expect(rows.value[0].dataArray).toEqual([['2031-04-07T00:00:00Z', [431]]]);
      expect((await call(page, 'GET', `${V}Things(${sy.get(URN + 'workspace:owner')})`, 'friend')).status).toBe(404);
    });

    test('PUT, PATCH and DELETE are refused, and nothing is removed (§9.1)', async () => {
      const sy = await things(page);
      const bow = sy.get(URN + 'sensor:bow')!;
      const weather = json(await call(page, 'GET', `${V}Things(${bow})/MultiDatastreams`, 'owner')).value
        .find((d: any) => d.properties.outputName.startsWith('weather__'))['@iot.id'];
      for (const [method, path] of [['PUT', `${V}Things(${bow})`], ['DELETE', `${V}Things(${bow})`], ['DELETE', `${V}MultiDatastreams(${weather})`],
        ['PATCH', `${V}Things(${bow})`]]) {
        const a = await call(page, method, path, 'owner', method === 'DELETE' ? undefined : {});
        expect(a.status, `${method} ${path}`).toBe(403);
      }
      expect((await call(page, 'GET', `${V}Things(${bow})`, 'owner')).status).toBe(200);
      expect((await call(page, 'GET', `${V}MultiDatastreams(${weather})`, 'owner')).status).toBe(200);
    });

    test('a Task is published on its capability\'s MQTT topic at once; its outcome is the receiver\'s latest status report (§9.2, AT-39)', async () => {
      test.setTimeout(120_000);
      const user = 'svc-new-model-2';
      // A receiver registers as any model does (FR-28): a Thing in its own Project, then a TaskingCapability and a
      // status Datastream on it, the Actuator and the Sensor in the Thing's Projects.
      const pid = json(await call(page, 'GET', `${V}Projects${q({ $filter: "name eq 'model-new-model-2'" })}`, user)).value[0]['@iot.id'];
      const reg = await call(page, 'POST', `${V}Things`, user, { name: 'New model 2', description: 'e2e',
        properties: { uid: URN + 'process:new-model-2', parent: URN + 'process:models', assetType: 'Process' }, Projects: [{ '@iot.id': pid }] });
      expect(reg.status, reg.text).toBe(201);
      const tid = idOf(reg.headers.location);
      const projects = await projectsOf(page, tid, user);
      const cap = await call(page, 'POST', `${V}Things(${tid})/TaskingCapabilities`, user, {
        name: 'E2E', description: 'e2e', properties: { inputName: 'e2e' },
        taskingParameters: { type: 'DataRecord', name: 'record', label: 'E2E', fields: [
          { type: 'Quantity', name: 'level', label: 'Level', definition: DEF + 'level', uom: { code: '1' }, constraint: { type: 'AllowedValues', intervals: [[1, 10]] } }] },
        Actuator: { name: 'e2e', description: 'e2e', encodingType: 'text/plain', metadata: 'e2e', Projects: projects },
      });
      expect(cap.status, cap.text).toBe(201);
      const capId = idOf(cap.headers.location);
      const st = await call(page, 'POST', `${V}Things(${tid})/Datastreams`, user, {
        name: 'Task status', description: 'e2e', observationType: OM + 'OM_Observation', unitOfMeasurement: { name: null, symbol: null, definition: null },
        ObservedProperty: { name: 'status', definition: DEF + 'status', description: 'Task status' }, Sensor: sensor(projects),
        properties: { outputName: 'status', resultSchema: { type: 'DataRecord', fields: [
          { type: 'Count', name: 'task', label: 'Task', definition: DEF + 'task' },
          { type: 'Text', name: 'code', label: 'Status', definition: DEF + 'code' },
          { type: 'Text', name: 'message', label: 'Message', definition: DEF + 'message' }] } },
      });
      expect(st.status, st.text).toBe(201);
      const statusId = idOf(st.headers.location);
      const foi = json(await call(page, 'GET', `${V}FeaturesOfInterest?$top=1`, user)).value[0]['@iot.id'];
      const topic = `v1.1/TaskingCapabilities(${capId})/Tasks`;
      expect((await call(page, 'GET', `api/mqtt${q({ topic })}`, null)).status).toBe(401);
      const out = await page.evaluate(async ({ topic, capId, statusId, foi, svc, owner }) => {
        // The receiver: an MQTT subscription, carried over HTTP as a streaming fetch through the relay, one entity per line.
        const res = await fetch(`api/mqtt?topic=${encodeURIComponent(topic)}`, { headers: { authorization: svc } });
        const reader = res.body!.getReader();
        const firstLine = (async () => {
          let buf = '';
          for (;;) {
            const { value, done } = await reader.read();
            if (done) return null;
            buf += new TextDecoder().decode(value);
            const i = buf.indexOf('\n');
            if (i >= 0) return JSON.parse(buf.slice(0, i));
          }
        })();
        const t0 = performance.now();
        const sent = await fetch(`api/v1.1/TaskingCapabilities(${capId})/Tasks`, {
          method: 'POST', headers: { authorization: owner, 'content-type': 'application/json' }, body: JSON.stringify({ taskingParameters: { level: 3 } }),
        });
        const answeredAfter = performance.now() - t0;
        const task = await firstLine;
        const publishedAfter = performance.now() - t0;
        // The receiver validates and reports (FR-27): observations on its status Datastream.
        const posted: number[] = [];
        for (const code of ['ACCEPTED', 'COMPLETED']) {
          posted.push((await fetch(`api/v1.1/Datastreams(${statusId})/Observations`, {
            method: 'POST', headers: { authorization: svc, 'content-type': 'application/json' },
            body: JSON.stringify({ phenomenonTime: new Date().toISOString(), result: { task: task['@iot.id'], code, message: '' }, FeatureOfInterest: { '@iot.id': foi } }),
          })).status);
        }
        const reports = (await (await fetch(`api/v1.1/Datastreams(${statusId})/Observations?$filter=${encodeURIComponent(`result/task eq ${task['@iot.id']}`)}&$orderby=id%20asc`,
          { headers: { authorization: owner } })).json()).value.map((o: any) => o.result.code);
        await reader.cancel();
        return { status: res.status, ctype: res.headers.get('content-type'), task, answer: sent.status, location: sent.headers.get('location'),
          answeredAfter, publishedAfter, posted, reports };
      }, { topic, capId, statusId, foi, svc: auth(user), owner: auth('owner') });
      expect(out.status).toBe(200);
      expect(out.ctype).toMatch(/^application\/x-ndjson/);
      expect(out.task.taskingParameters).toEqual({ level: 3 });
      expect(out.task).not.toHaveProperty('sender'); // a SensorThings Task carries no sender
      expect(out.answer).toBe(201);
      expect(idOf(out.location)).toBe(out.task['@iot.id']);
      expect(out.answeredAfter).toBeLessThan(3000); // answered at once: no hold
      expect(out.publishedAfter).toBeLessThan(3000);
      expect(out.posted).toEqual([201, 201]);
      expect(out.reports).toEqual(['ACCEPTED', 'COMPLETED']); // the outcome is the latest report
    });
  });
}
