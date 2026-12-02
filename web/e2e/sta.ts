// SensorThings requests made by the page (so through the Service Worker relay to the back-end worker), for the
// browser tests: the server as a configured FROST-Server answers them (docs/sta-subset.md). A Thing is found by
// `properties/uid`, a datastream by `properties/outputName`; a record is a MultiDatastream (its result an array in its
// `properties/fields` order), a log a Datastream (its result an object). A Task's status is reported as observations
// on its receiver's `status` Datastream (§9.2).
import { expect, Page } from '@playwright/test';

export const V = 'api/v1.1/';
export const URN = 'urn:x-barge:';
/** DEMO CREDENTIALS (PR-07): the demonstrator's labelled demo accounts. */
export const DEMO: Record<string, string> = {
  owner: 'demo-owner', friend: 'demo-friend', analyst: 'demo-analyst', 'svc-importer': 'svc-demo', 'svc-new-model-1': 'svc-demo',
  'svc-new-model-2': 'svc-demo', 'svc-data-cleanse': 'svc-demo', 'svc-summaries': 'svc-demo', 'svc-analysis': 'svc-demo',
};
export type User = string;

export interface Answer {
  status: number;
  text: string;
  location: string | null;
}

export const auth = (user: User) => 'Basic ' + Buffer.from(`${user}:${DEMO[user] ?? 'wrong'}`).toString('base64');
export const q = (o: Record<string, string>) => '?' + new URLSearchParams(o).toString();
/** The id a `Location` names (`.../Kind(n)`). */
export const idOf = (loc: string | null) => Number(/\((\d+)\)\/?$/.exec(loc ?? '')?.[1] ?? NaN);

export async function call(page: Page, method: string, path: string, user: User | null = 'owner', body?: unknown): Promise<Answer> {
  const a = user ? auth(user) : null;
  return page.evaluate(async ({ method, path, a, body }) => {
    const headers: Record<string, string> = {};
    if (a) headers.authorization = a;
    if (body !== undefined) headers['content-type'] = 'application/json';
    const r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    return { status: r.status, text: await r.text(), location: r.headers.get('location') };
  }, { method, path, a, body });
}

export async function get(page: Page, path: string, user: User = 'owner') {
  const a = await call(page, 'GET', path, user);
  expect(a.status, path).toBe(200);
  return JSON.parse(a.text);
}

/** null where the server does not answer 200 (it is starting, or the resource is absent). */
export async function getOrNull(page: Page, path: string, user: User = 'owner') {
  try {
    const a = await call(page, 'GET', path, user);
    return a.status === 200 ? JSON.parse(a.text) : null;
  } catch {
    return null;
  }
}

/** Every entity of a collection, following @iot.nextLink. */
export async function all(page: Page, path: string, user: User = 'owner'): Promise<any[]> {
  const out: any[] = [];
  let p: string | null = path;
  while (p) {
    const j = await get(page, p, user);
    out.push(...(j.value ?? []));
    const next: string | undefined = j['@iot.nextLink'];
    p = next ? 'api/' + next.slice(next.indexOf('v1.1/')) : null;
  }
  return out;
}

/** uid -> Thing id, as `user` sees them (the lowest id wins). */
export async function things(page: Page, user: User = 'owner'): Promise<Map<string, number>> {
  const list = await all(page, `${V}Things${q({ $top: '1000', $orderby: 'id desc' })}`, user);
  return new Map(list.map((t) => [t.properties.uid, t['@iot.id']]));
}

/** A datastream, with `path` (`MultiDatastreams(n)` or `Datastreams(n)`), `outputName` and `fields` (without time). */
export interface Stream {
  path: string;
  kind: 'Datastreams' | 'MultiDatastreams';
  id: number;
  outputName: string;
  fields: any[];
  phenomenonTime: string | null;
  entity: any;
}

const asStream = (kind: 'Datastreams' | 'MultiDatastreams', d: any): Stream => ({
  path: `${kind}(${d['@iot.id']})`, kind, id: d['@iot.id'], outputName: d.properties?.outputName, entity: d,
  fields: (kind === 'MultiDatastreams' ? d.properties?.fields : d.properties?.resultSchema?.fields) ?? [], phenomenonTime: d.phenomenonTime ?? null,
});

/** A Thing's datastreams, both kinds; empty when the Thing is absent to `user`. */
export async function streams(page: Page, uid: string, user: User = 'owner'): Promise<Stream[]> {
  const tid = (await things(page, user)).get(uid);
  if (tid === undefined) return [];
  const out: Stream[] = [];
  for (const kind of ['Datastreams', 'MultiDatastreams'] as const) {
    for (const d of await all(page, `${V}Things(${tid})/${kind}${q({ $top: '1000' })}`, user)) out.push(asStream(kind, d));
  }
  return out;
}

export async function stream(page: Page, uid: string, output: string, user: User = 'owner'): Promise<Stream | undefined> {
  return (await streams(page, uid, user)).find((d) => d.outputName === output);
}

/** Every datastream `user` can see, both kinds. */
export async function allStreams(page: Page, user: User = 'owner'): Promise<Stream[]> {
  const out: Stream[] = [];
  for (const kind of ['Datastreams', 'MultiDatastreams'] as const) {
    for (const d of await all(page, `${V}${kind}${q({ $top: '1000' })}`, user)) out.push(asStream(kind, d));
  }
  return out;
}

/** The query of `obs`: a time range (ISO 8601, inclusive), a count, and the order (by time, or as made). */
export interface ObsQuery {
  from?: string;
  until?: string;
  top?: number;
  order?: 'time' | 'made' | 'latest';
}

export function obsPath(ds: Stream, o: ObsQuery = {}): string {
  const p: Record<string, string> = { $resultFormat: 'dataArray', $select: 'phenomenonTime,result',
    $orderby: o.order === 'made' ? 'id asc' : o.order === 'latest' ? 'id desc' : 'phenomenonTime asc', $top: String(o.top ?? 50000) };
  const cond = [o.from ? `phenomenonTime ge ${o.from}` : '', o.until ? `phenomenonTime le ${o.until}` : ''].filter(Boolean);
  if (cond.length) p.$filter = cond.join(' and ');
  return `${V}${ds.path}/Observations${q(p)}`;
}

/** Observations as records `{time, field...}` (null for a missing value); every page unless `top` is given. */
export async function obs(page: Page, ds: Stream, o: ObsQuery = {}, user: User = 'owner'): Promise<Record<string, any>[]> {
  const names = ds.fields.map((f) => f.name);
  const out: Record<string, any>[] = [];
  let p: string | null = obsPath(ds, o);
  while (p) {
    const j = await get(page, p, user);
    for (const b of j.value ?? []) {
      for (const [t, res] of b.dataArray ?? []) {
        const r: Record<string, any> = ds.kind === 'MultiDatastreams' ? Object.fromEntries(names.map((n, i) => [n, res?.[i] ?? null])) : { ...(res ?? {}) };
        out.push({ time: String(t).split('/')[0], ...r });
      }
    }
    const next: string | undefined = j['@iot.nextLink'];
    p = next && o.top === undefined ? 'api/' + next.slice(next.indexOf('v1.1/')) : null;
  }
  return out;
}

/** A Thing's TaskingCapability by `properties/inputName`. */
export async function capability(page: Page, uid: string, input: string, user: User = 'owner'): Promise<any | undefined> {
  const tid = (await things(page, user)).get(uid);
  if (tid === undefined) return undefined;
  return (await all(page, `${V}Things(${tid})/TaskingCapabilities`, user)).find((c) => c.properties?.inputName === input);
}

/** Create a Task: the POST answers at once (201); returns the answer and the Task's id. */
export async function task(page: Page, uid: string, input: string, parameters: Record<string, unknown>, user: User = 'owner'): Promise<{ status: number; id: number }> {
  const cap = await capability(page, uid, input, user);
  expect(cap, `${uid} ${input}`).toBeTruthy();
  const r = await call(page, 'POST', `${V}TaskingCapabilities(${cap['@iot.id']})/Tasks`, user, { taskingParameters: parameters });
  return { status: r.status, id: idOf(r.location) };
}

/** A Task's status reports, oldest first: the observations on the receiver's `status` Datastream naming it. */
export async function reports(page: Page, uid: string, taskId: number, user: User = 'owner'): Promise<{ code: string; message?: string; time: string }[]> {
  const st = await stream(page, uid, 'status', user);
  if (!st) return [];
  const j = await get(page, `${V}${st.path}/Observations${q({ $filter: `result/task eq ${taskId}`, $orderby: 'id asc', $top: '1000' })}`, user);
  return (j.value ?? []).map((o: any) => ({ ...o.result, time: o.phenomenonTime }));
}

/** Wait for a Task's final report (COMPLETED, FAILED or REJECTED); every report's code, oldest first. */
export async function settle(page: Page, uid: string, taskId: number, timeout: number, user: User = 'owner'): Promise<{ code: string; message?: string }[]> {
  let got: { code: string; message?: string }[] = [];
  await expect.poll(async () => {
    got = await reports(page, uid, taskId, user);
    return got[got.length - 1]?.code ?? '';
  }, { timeout, intervals: [250] }).toMatch(/COMPLETED|FAILED|REJECTED/);
  return got;
}
