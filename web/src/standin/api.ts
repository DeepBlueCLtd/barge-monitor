// The data server's HTTP interface: a stand-in that behaves as a configured FROST-Server (FR-06c;
// docs/v4-interfaces.md §9; backend/barge/api.py, the reference). The stand-in has no framework, so this module
// does what FastAPI's routing and the Python `Gate` do, with the same answers and captured messages (PR-06):
//
// * the subset of the OGC SensorThings API 1.1 this system uses (docs/sta-subset.md), under /v1.1: Things,
//   Projects, (Multi)Datastreams, FeaturesOfInterest, Observations, TaskingCapabilities, Tasks, CreateObservations;
// * integer ids; POST always creates (201 with a Location): clients look up by properties/uid and outputName first;
// * $top (capped), $skip, $count, $orderby, $expand one level, $select with $resultFormat=dataArray, and $filter
//   comparisons joined by `and`; anything else 400; a missing value is null; @iot.nextLink while more remain;
// * PUT, PATCH and DELETE answer 403; errors are FROST's JSON, 401 and 403 HTML pages; no 503 (no answer at all);
// * MQTT (§9.2): GET /mqtt?topic=… is an NDJSON stream of what FROST would publish on that topic, each message only
//   to a subscriber who may read it (auth.mqtt.fineGrainedAuth). The stand-in's only path FROST does not have;
// * Basic authentication, 401 with WWW-Authenticate; a Thing the account may not read is absent (404), with
//   everything under it (the Projects plugin, §9.3).
import { Account, globalRoles, projectRoles } from './accounts';
import { SOSA, URN } from './constants';
import { parseQs, qsDict } from './py';
import { Cols, CommandRec, ControlstreamRec, DatastreamRec, FeatureRec, ProjectRec, Store, Subscription, SystemRec } from './resources';
import { PROFILE_UID, type Server } from './server';
import { PushStream } from './stream';
import type { Component, DataRecord } from './swe';
import type { ComponentId, Letter, Tap } from './tap';
import { iso, parseIso } from './time';

export const V = '/v1.1';
export const MQTT = '/mqtt';
const OM = 'http://www.opengis.net/def/observationType/OGC-OM/2.0/';
const COMPLEX = OM + 'OM_ComplexObservation';
const OM_OBS = OM + 'OM_Observation';
const OBS_TYPE: Record<string, string> = {
  Quantity: OM + 'OM_Measurement', Count: OM + 'OM_CountObservation', Category: OM + 'OM_CategoryObservation',
  Boolean: OM + 'OM_TruthObservation', Text: OM_OBS, Time: OM_OBS,
};
const TYPE_OF: Record<string, string> = {
  [OM + 'OM_Measurement']: 'Quantity', [OM + 'OM_CountObservation']: 'Count', [OM + 'OM_CategoryObservation']: 'Category',
  [OM + 'OM_TruthObservation']: 'Boolean', [OM_OBS]: 'Text',
};
const FIELD_TYPES = new Set(['Quantity', 'Count', 'Category', 'Boolean', 'Text', 'Time']);
const CONFORMANCE = [
  'http://www.opengis.net/spec/iot_sensing/1.1/req/datamodel',
  'http://www.opengis.net/spec/iot_sensing/1.1/req/resource-path/resource-path-to-entities',
  'http://www.opengis.net/spec/iot_sensing/1.1/req/request-data',
  'http://www.opengis.net/spec/iot_sensing/1.1/req/create-update-delete',
  'http://www.opengis.net/spec/iot_sensing/1.1/req/data-array/data-array',
  'http://www.opengis.net/spec/iot_sensing/1.1/req/multi-datastream',
  'http://www.opengis.net/spec/iot_sensing/1.1/req/create-observations-via-mqtt/observations-creation',
  'http://www.opengis.net/spec/iot_tasking/1.0/req/tasking-core',
  'https://fraunhoferiosb.github.io/FROST-Server/extensions/DataModel-Projects.html',
];
const ENTITY_SETS = ['Things', 'Projects', 'Locations', 'HistoricalLocations', 'Datastreams', 'MultiDatastreams', 'Sensors',
  'ObservedProperties', 'FeaturesOfInterest', 'Observations', 'Actuators', 'TaskingCapabilities', 'Tasks'];
const REASONS: Record<number, string> = {
  400: 'Bad Request', 401: 'Unauthorized', 403: 'Forbidden', 404: 'Not Found', 405: 'Method Not Allowed',
  409: 'Conflict', 415: 'Unsupported Media Type', 500: 'Internal Server Error',
};
const REFEREE = '/demonstrator/referee';
const NDJSON = 'application/x-ndjson';
const DEFAULT_TOP = 100; // FROST's defaultTop
export const MAX_TOP = 50_000; // the deployment's maxTop (deploy/frost/frost.env); a larger $top is served capped
const SHOWN = 4 * 4000;
const PRECISION = 2;
const COMPONENTS = new Set(['folder', 'importer', 'server', 'models', 'scilibs', 'client']);
const MQTT_TOPIC = /^v1\.1\/(?:(TaskingCapabilities|Datastreams|MultiDatastreams)\((\d+)\)\/)?(Tasks|Observations)$/;

export interface HttpRequest {
  method: string;
  path: string;
  query: string;
  body: Uint8Array | null;
  headers: [string, string][];
  rootPath: string;
  origin: string;
}

export interface HttpResponse {
  status: number;
  headers: [string, string][];
  body: Uint8Array;
  /** An MQTT topic: the body never ends on its own (§9.2). */
  stream?: PushStream;
}

/** What the HTTP layer needs of the running back end. */
export interface ApiRuntime {
  server: Server | null;
  store: Store;
  tap: Tap;
  running: boolean;
  accounts: { authenticate(header: string | null | undefined): Account | null };
  hub: { subscribe(s: Subscription): Subscription; unsubscribe(s: Subscription): void; subscribers(topic: string): Subscription[] };
  real(): number;
  publish(topic: string, message: Record<string, unknown>, thing?: SystemRec | null, task?: { parameters: Record<string, unknown> } | null): number;
}

class Refusal extends Error {
  constructor(readonly status: number, readonly description: string, readonly headers: [string, string][] = []) {
    super(description);
  }
}

interface Reply {
  status: number;
  headers: [string, string][];
  body: string;
  stream?: PushStream;
}

function htmlEscape(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#x27;');
}

/** FROST's refusals: JSON from the application; HTML from the authentication filter (401, 403), as Tomcat's pages
 * are. No client may rely on a body (§9.1). */
function refusalPage(status: number, description: string, headers: [string, string][] = []): Reply {
  if (status === 401 || status === 403) {
    const title = `HTTP Status ${status} – ${REASONS[status] ?? 'Error'}`;
    return {
      status, headers: [['content-type', 'text/html; charset=utf-8'], ...headers],
      body: `<!doctype html><html lang="en"><head><title>${title}</title></head><body><h1>${title}</h1><p>${htmlEscape(description)}</p></body></html>`,
    };
  }
  return json({ code: status, type: 'error', message: description }, status, headers);
}

function json(body: unknown, status = 200, headers: [string, string][] = []): Reply {
  return { status, headers: [['content-type', 'application/json'], ...headers], body: JSON.stringify(body) };
}

function letterForRequest(method: string, path: string): Letter {
  const p = path.replace(/\/+$/, '');
  if (p.startsWith(REFEREE)) return 'I';
  if (method === 'POST' && p.endsWith('/Tasks')) return 'K';
  if (method === 'POST' && (p.endsWith('/Observations') || p.endsWith('/CreateObservations'))) return 'O';
  return 'Q';
}

function letterForResponse(status: number, path: string, query: string): Letter {
  const p = path.replace(/\/+$/, '');
  if (status >= 400) return 'H';
  if (p.startsWith(REFEREE)) return 'I';
  let q = query;
  try {
    q = decodeURIComponent(query.replace(/\+/g, ' '));
  } catch { /* as it is */ }
  if (q.includes(PROFILE_UID)) return 'P';
  if (p.endsWith('/Observations')) return 'O';
  return 'D';
}

function shown(b: Uint8Array | string): string {
  const s = typeof b === 'string' ? b : new TextDecoder().decode(b.subarray(0, SHOWN));
  const n = b.length;
  return n <= SHOWN ? s : s.slice(0, SHOWN) + `… (${n} bytes in all)`;
}

// --- Projects (§9.3) -------------------------------------------------------------------------------
/** What one account may do, worked out on every request from its current role (FR-116). */
export class Access {
  readonly globalRoles: Set<string>;
  private cache = new Map<number, Set<string>>();

  constructor(private readonly store: Store, readonly acct: Account) {
    this.globalRoles = globalRoles(acct);
  }

  roles(pid: number): Set<string> {
    let r = this.cache.get(pid);
    if (!r) {
      const p = this.store.projects.get(pid);
      r = p ? projectRoles(this.acct, p.name) : new Set();
      this.cache.set(pid, r);
    }
    return r;
  }

  readsProject(p: ProjectRec): boolean {
    return this.globalRoles.has('read') || p.public || this.roles(p.id).size > 0;
  }

  /** FROST's rule: the global read role, or a public Project, or any role in one of the Thing's Projects. */
  reads(thing: SystemRec | null | undefined): boolean {
    if (!thing) return false;
    if (this.globalRoles.has('read')) return true;
    return thing.projects.some((pid) => {
      const p = this.store.projects.get(pid);
      return !!p && (p.public || this.roles(pid).size > 0);
    });
  }

  createsUnder(thing: SystemRec): boolean {
    return thing.projects.some((pid) => this.roles(pid).has('create'));
  }

  tasks(thing: SystemRec): boolean {
    return thing.projects.some((pid) => this.roles(pid).has('create') || this.roles(pid).has('taskcreate'));
  }
}

// --- $filter: the comparisons this system uses (docs/sta-subset.md) --------------------------------------
type Lit = string | number | boolean | null | { time: string };
type Cond = [string, string, Lit];
const OPS = new Set(['eq', 'ne', 'gt', 'ge', 'lt', 'le']);
const FILTER_HELP = "the stand-in's $filter offers comparisons (eq, ne, gt, ge, lt, le) of a property path with a literal, joined by 'and' (docs/sta-subset.md)";
const TOKEN = /\s*(?:('(?:[^']|'')*')|(\d{4}-\d\d-\d\dT[0-9:.]+(?:Z|[+-]\d\d:\d\d))|(-?\d+(?:\.\d+)?(?![\w-]))|([A-Za-z_@$][\w@.]*(?:\/[A-Za-z_@][\w@.]*)*))/y;

export function parseFilter(text: string | undefined): Cond[] {
  if (!text) return [];
  const toks: [string, unknown][] = [];
  let pos = 0;
  while (pos < text.length) {
    if (!text.slice(pos).trim()) break;
    TOKEN.lastIndex = pos;
    const m = TOKEN.exec(text);
    if (!m || TOKEN.lastIndex === pos) throw new Refusal(400, `$filter: cannot read '${text.slice(pos, pos + 20)}'; ${FILTER_HELP}`);
    if (m[1] !== undefined) toks.push(['lit', m[1].slice(1, -1).replace(/''/g, "'")]);
    else if (m[2] !== undefined) toks.push(['lit', { time: m[2] }]);
    else if (m[3] !== undefined) toks.push(['lit', Number(m[3])]);
    else {
      const w = m[4];
      if (w === 'true' || w === 'false' || w === 'null') toks.push(['lit', w === 'null' ? null : w === 'true']);
      else if (OPS.has(w) || w === 'and') toks.push(['op', w]);
      else toks.push(['path', w]);
    }
    pos = TOKEN.lastIndex;
  }
  const out: Cond[] = [];
  let i = 0;
  while (i < toks.length) {
    if (toks.length - i < 3) throw new Refusal(400, `$filter: incomplete comparison; ${FILTER_HELP}`);
    const [[k1, path], [k2, op], [k3, val]] = toks.slice(i, i + 3);
    if (k1 !== 'path' || k2 !== 'op' || !OPS.has(op as string) || k3 !== 'lit') throw new Refusal(400, `$filter: not a comparison; ${FILTER_HELP}`);
    out.push([path as string, op as string, val as Lit]);
    i += 3;
    if (i < toks.length) {
      if (!(toks[i][0] === 'op' && toks[i][1] === 'and')) throw new Refusal(400, `$filter: comparisons are joined by 'and' only; ${FILTER_HELP}`);
      i += 1;
    }
  }
  return out;
}

const isTime = (v: unknown): v is { time: string } => typeof v === 'object' && v !== null && 'time' in v;

function cmp(a: unknown, op: string, b: Lit): boolean {
  let x = a;
  let y: unknown = b;
  if (isTime(b)) {
    y = parseIso(b.time);
    if (typeof a === 'string') {
      try {
        x = parseIso(a.split('/')[0]);
      } catch {
        return false;
      }
    }
  }
  if (op === 'eq') return x === y || (x === undefined && y === null);
  if (op === 'ne') return !(x === y || (x === undefined && y === null));
  if (x === null || x === undefined || y === null) return false;
  if (typeof x !== typeof y) return false;
  const xx = x as number | string;
  const yy = y as number | string;
  return op === 'gt' ? xx > yy : op === 'ge' ? xx >= yy : op === 'lt' ? xx < yy : xx <= yy;
}

function at(entity: Record<string, unknown>, path: string): unknown {
  let cur: unknown = entity;
  for (let part of path.split('/')) {
    if (part === 'id') part = '@iot.id';
    if (typeof cur !== 'object' || cur === null || !(part in (cur as object))) return undefined;
    cur = (cur as Record<string, unknown>)[part];
  }
  return cur;
}

function matches(entity: Record<string, unknown>, conds: Cond[]): boolean {
  return conds.every(([p, op, v]) => cmp(at(entity, p), op, v));
}

// --- values ------------------------------------------------------------------------------------------
/** api._decode: one published value, as stored (numbers as float, NaN missing; times as simulated seconds). */
function decode(name: string, ty: string, v: unknown): unknown {
  if (v === null || v === undefined) return ['Quantity', 'Count', 'Boolean', 'Time'].includes(ty) ? NaN : null;
  if (ty === 'Quantity') {
    if (typeof v !== 'number') throw new Refusal(400, `${name}: a Quantity is a number or null, not ${JSON.stringify(v)}`);
    return v;
  }
  if (ty === 'Count') {
    if (typeof v !== 'number' || !Number.isInteger(v)) throw new Refusal(400, `${name}: a Count is a whole number or null`);
    return v;
  }
  if (ty === 'Boolean') {
    if (typeof v !== 'boolean') throw new Refusal(400, `${name}: a Boolean is true, false or null`);
    return v ? 1 : 0;
  }
  if (ty === 'Time') {
    if (v === '') return NaN;
    if (typeof v !== 'string') throw new Refusal(400, `${name}: not an ISO 8601 time`);
    try {
      return parseIso(v);
    } catch {
      throw new Refusal(400, `${name}: not an ISO 8601 time`);
    }
  }
  if (typeof v !== 'string') throw new Refusal(400, `${name}: a ${ty} is text`);
  return v;
}

const round2 = (x: number) => Math.round(x * 10 ** PRECISION) / 10 ** PRECISION;

/** api._column: one column of values as JSON (null for a missing value). */
function column(fd: Component, v: ArrayLike<unknown>): unknown[] {
  const ty = fd.type;
  const num = (x: unknown) => (x === null || x === undefined ? NaN : Number(x));
  if (ty === 'Quantity') return Array.from(v, (x) => (Number.isNaN(num(x)) ? null : round2(num(x))));
  if (ty === 'Count') return Array.from(v, (x) => (Number.isNaN(num(x)) ? null : Math.trunc(num(x))));
  if (ty === 'Boolean') return Array.from(v, (x) => (Number.isNaN(num(x)) ? null : !!num(x)));
  if (ty === 'Time') return Array.from(v, (x) => (Number.isFinite(num(x)) ? iso(num(x)) : null));
  return Array.from(v, (x) => (typeof x === 'number' && Number.isNaN(x) ? null : x ?? null));
}

function uom(f: Component): Record<string, string | null> {
  const code = f.uom?.code;
  if (f.type === 'Quantity' && code) return { name: code, symbol: code, definition: `http://unitsofmeasure.org/ucum.html#para-${code}` };
  return { name: null, symbol: null, definition: null };
}

// --- resource paths ---------------------------------------------------------------------------------------
const SEGMENT = /^([A-Za-z]+)(?:\((\d+|'[^']*')\))?$/;

function parsePath(rel: string): [string, number | null][] {
  const out: [string, number | null][] = [];
  for (const p of rel.split('/').filter(Boolean)) {
    const m = SEGMENT.exec(p);
    if (!m) throw new Refusal(404, `Path is not valid: ${p}`);
    if (m[2] !== undefined && m[2].startsWith("'")) throw new Refusal(404, 'Not Found'); // ids are integers here
    out.push([m[1], m[2] !== undefined ? parseInt(m[2], 10) : null]);
  }
  return out;
}

interface Opts {
  top: number;
  skip: number;
  count: boolean;
  filter: Cond[];
  expand: string[];
  orderby: string;
  select: string[];
  dataArray: boolean;
}

interface Ctx {
  method: string;
  rel: string;
  query: string;
  q: Map<string, string>;
  pairs: [string, string][];
  base: string;
  body: Uint8Array;
  account: Account;
  access: Access;
  model: string | null;
  quiet: boolean;
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);

export class Api {
  constructor(private readonly rt: ApiRuntime) {}

  private srv(): Server {
    return this.rt.server!;
  }

  private get store(): Store {
    return this.rt.store;
  }

  /** One request through the seam: the Python `Gate`. null: no answer at all (starting or down, §9.1). */
  async handle(req: HttpRequest): Promise<HttpResponse | null> {
    const rt = this.rt;
    if (!rt.running) return null;
    const tap = rt.tap;
    const method = req.method.toUpperCase();
    const rel = req.path || '/';
    const headers = new Map<string, string>();
    for (const [k, v] of req.headers) headers.set(k.toLowerCase(), v);
    const body = req.body ?? new Uint8Array(0);
    const auth = headers.get('authorization') ?? null;
    const acct = rt.accounts.authenticate(auth);
    const model = headers.get('x-tap-model') || null;
    const quiet = headers.get('x-tap-quiet') === '1';
    const who: ComponentId = model ? 'models' : (acct && COMPONENTS.has(acct.component) ? acct.component : 'client') as ComponentId;
    const opts = { model: model ?? undefined, quiet };
    const hopText = headers.get('x-tap-hop') ?? '1';
    const ask = `${method} ${rel}${req.query ? '?' + req.query : ''}`;
    let prev = tap.beginChain(headers.get('x-tap-chain') ?? null, /^\d+$/.test(hopText) ? parseInt(hopText, 10) : 1);
    const chainId = tap.chainId();
    tap.emit(who, 'server', letterForRequest(method, rel), model ? `${model}: ${ask}` : ask,
      quiet ? null : ask + (auth ? `\nAuthorization: ${auth}` : '') + (body.length ? '\n\n' + shown(body) : ''), opts);
    let hops = tap.endChain(prev);

    let resp: Reply;
    if (!acct) { // as FROST's filter answers; the relay drops WWW-Authenticate (D-226)
      resp = refusalPage(401, 'valid credentials are needed', [['www-authenticate', 'Basic realm="FROST-Server"']]);
    } else {
      const pairs = parseQs(req.query || '');
      const ctx: Ctx = {
        method, rel, query: req.query || '', q: qsDict(pairs), pairs, body, account: acct, access: new Access(this.store, acct),
        model, quiet, base: (req.origin + (req.rootPath || '')).replace(/\/+$/, ''),
      };
      try {
        resp = await this.route(ctx);
      } catch (e) {
        if (e instanceof Refusal) resp = refusalPage(e.status, e.description, e.headers);
        else throw e;
      }
    }
    const payload = new TextEncoder().encode(resp.body);
    const out: [string, string][] = resp.headers.filter(([k]) => k.toLowerCase() !== 'content-length');
    if (!resp.stream) out.push(['content-length', String(payload.length)]);
    out.push(['x-tap-hops', String(hops + 1)]);
    prev = tap.beginChain(chainId, hops); // the response is on its request's chain
    const summary = `${resp.status} ${rel}` + (resp.stream ? ' (subscribed)' : '');
    tap.emit('server', who, letterForResponse(resp.status, rel, req.query || ''), model ? `${model}: ${summary}` : summary,
      quiet ? null : resp.stream ? 'MQTT topic open: messages follow as they are published' : shown(resp.body), opts);
    hops = tap.endChain(prev);
    return { status: resp.status, headers: out, body: method === 'HEAD' ? new Uint8Array(0) : payload, stream: resp.stream };
  }

  // --- routing ---------------------------------------------------------------------------------------
  private async route(c: Ctx): Promise<Reply> {
    const m = c.method;
    if (c.rel.startsWith(REFEREE + '/') && m === 'POST') return this.referee(c, c.rel.slice(REFEREE.length + 1));
    if (c.rel === MQTT) {
      if (m !== 'GET') throw new Refusal(405, `${m} is not allowed here`);
      return this.mqtt(c);
    }
    if (m === 'PUT' || m === 'PATCH' || m === 'DELETE') { // no account holds an update or delete role (D-224)
      throw new Refusal(403, `${m} is not allowed for this account: nothing is replaced or deleted`);
    }
    if (!(c.rel === V || c.rel.startsWith(V + '/'))) throw new Refusal(404, `Not Found: ${c.rel}`);
    const segs = parsePath(c.rel.slice(V.length));
    if (!segs.length) {
      if (m !== 'GET') throw new Refusal(405, `${m} is not allowed here`);
      return json({ value: ENTITY_SETS.map((n) => ({ name: n, url: `${c.base}${V}/${n}` })), serverSettings: { conformance: CONFORMANCE } });
    }
    if (m === 'POST') return this.post(c, segs);
    if (m !== 'GET' && m !== 'HEAD') throw new Refusal(405, `${m} is not allowed here`);
    return json(this.get(c, segs));
  }

  // --- entities as served ---------------------------------------------------------------------------------
  private selfLink(c: Ctx, kind: string, id: number): string {
    return `${c.base}${V}/${kind}(${id})`;
  }

  private nav(c: Ctx, kind: string, id: number, ...names: string[]): Record<string, string> {
    return Object.fromEntries(names.map((n) => [`${n}@iot.navigationLink`, `${c.base}${V}/${kind}(${id})/${n}`]));
  }

  private thingJson(c: Ctx, s: SystemRec, expand: string[] = []): Record<string, unknown> {
    const props: Record<string, unknown> = { uid: s.uid, definition: s.feature, assetType: s.asset, ...s.properties };
    // The profile is always there (FR-41); an honest server claims it only while its offering meets it, and a
    // misconfigured one claims it all the same (D-210): properties/claimed. FROST holds what configure.py wrote.
    if (s.uid === PROFILE_UID) props.claimed = this.srv().claimsProfile();
    if (s.parent) props.parent = s.parent;
    const out: Record<string, unknown> = {
      '@iot.selfLink': this.selfLink(c, 'Things', s.id), '@iot.id': s.id, name: s.label, description: s.description,
      properties: props,
      ...this.nav(c, 'Things', s.id, 'Locations', 'HistoricalLocations', 'Datastreams', 'MultiDatastreams', 'TaskingCapabilities', 'Projects'),
    };
    for (const e of expand) {
      if (e === 'Datastreams') out[e] = this.streamsOf(s.id, 'ds').map((d) => this.dsJson(c, d));
      else if (e === 'MultiDatastreams') out[e] = this.streamsOf(s.id, 'md').map((d) => this.dsJson(c, d));
      else if (e === 'TaskingCapabilities') out[e] = this.capsOf(s.id).map((x) => this.tcJson(c, x));
      else if (e === 'Projects') out[e] = this.projectsOf(c, s).map((p) => this.projectJson(c, p));
      else throw new Refusal(400, `$expand: ${e} is not offered on Things`);
    }
    return out;
  }

  private projectsOf(c: Ctx, s: SystemRec): ProjectRec[] {
    return s.projects.map((p) => this.store.projects.get(p)).filter((p): p is ProjectRec => !!p && c.access.readsProject(p));
  }

  private projectJson(c: Ctx, p: ProjectRec): Record<string, unknown> {
    return { '@iot.selfLink': this.selfLink(c, 'Projects', p.id), '@iot.id': p.id, name: p.name, description: p.description,
      public: p.public, properties: {}, ...this.nav(c, 'Projects', p.id, 'Things') };
  }

  private featureJson(c: Ctx, f: FeatureRec): Record<string, unknown> {
    return { '@iot.selfLink': this.selfLink(c, 'FeaturesOfInterest', f.id), '@iot.id': f.id, name: f.name,
      description: f.description, encodingType: 'application/geo+json', feature: { type: 'Point', coordinates: [0, 0] },
      properties: { uid: f.uid } };
  }

  private streamsOf(thingId: number, kind: 'ds' | 'md'): DatastreamRec[] {
    return [...this.store.datastreams.values()].filter((d) => d.system === thingId && d.kind === kind && this.srv().served(d));
  }

  private capsOf(thingId: number): ControlstreamRec[] {
    return [...this.store.controlstreams.values()].filter((x) => x.system === thingId);
  }

  private dsJson(c: Ctx, d: DatastreamRec, expand: string[] = []): Record<string, unknown> {
    const rec = this.srv().visible(d);
    const fields = rec.fields.filter((f) => !(f.type === 'Time' && f.name === 'time'));
    const span = this.srv().timeRange(d);
    const times = span ? `${iso(span[0])}/${iso(span[1])}` : null;
    const kind = d.kind === 'md' ? 'MultiDatastreams' : 'Datastreams';
    const props: Record<string, unknown> = { outputName: d.outputName };
    const out: Record<string, unknown> = { '@iot.selfLink': this.selfLink(c, kind, d.id), '@iot.id': d.id, name: d.name,
      description: d.description || d.name };
    if (d.kind === 'md') {
      out.observationType = COMPLEX;
      out.multiObservationDataTypes = fields.map((f) => OBS_TYPE[f.type]);
      out.unitOfMeasurements = fields.map(uom);
      props.fields = fields;
    } else {
      out.observationType = OM_OBS;
      out.unitOfMeasurement = uom({ type: 'Text', name: '' });
      props.resultSchema = { ...rec, fields };
    }
    Object.assign(out, { phenomenonTime: times, resultTime: times, properties: props,
      ...this.nav(c, kind, d.id, 'Thing', 'Sensor', d.kind === 'md' ? 'ObservedProperties' : 'ObservedProperty', 'Observations') });
    for (const e of expand) {
      if (e === 'Thing') out.Thing = this.thingJson(c, this.store.systems.get(d.system)!);
      else if (e === 'ObservedProperties' || e === 'ObservedProperty') {
        const ops = fields.map(opJson);
        out[e] = d.kind === 'md' ? ops : ops.slice(0, 1);
      } else throw new Refusal(400, `$expand: ${e} is not offered on ${kind}`);
    }
    return out;
  }

  private tcJson(c: Ctx, x: ControlstreamRec, expand: string[] = []): Record<string, unknown> {
    const out: Record<string, unknown> = { '@iot.selfLink': this.selfLink(c, 'TaskingCapabilities', x.id), '@iot.id': x.id,
      name: x.name, description: x.description || x.name, taskingParameters: x.schema, properties: { inputName: x.inputName },
      ...this.nav(c, 'TaskingCapabilities', x.id, 'Thing', 'Actuator', 'Tasks') };
    for (const e of expand) {
      if (e === 'Thing') out.Thing = this.thingJson(c, this.store.systems.get(x.system)!);
      else throw new Refusal(400, `$expand: ${e} is not offered on TaskingCapabilities`);
    }
    return out;
  }

  taskJson(c: { base: string }, k: CommandRec): Record<string, unknown> {
    return { '@iot.selfLink': `${c.base}${V}/Tasks(${k.id})`, '@iot.id': k.id, creationTime: k.creationTime,
      taskingParameters: k.parameters, 'TaskingCapability@iot.navigationLink': `${c.base}${V}/Tasks(${k.id})/TaskingCapability` };
  }

  // --- query options ---------------------------------------------------------------------------------------
  private options(c: Ctx): Opts {
    const q = c.q;
    const allowed = new Set(['$top', '$skip', '$count', '$orderby', '$filter', '$expand', '$select', '$resultFormat']);
    const bad = [...q.keys()].filter((k) => k.startsWith('$') && !allowed.has(k));
    if (bad.length) throw new Refusal(400, `query option ${bad[0]} is not offered by the stand-in (docs/sta-subset.md)`);
    const int = (k: string, dflt: number) => {
      const v = q.get(k);
      if (v === undefined) return dflt;
      if (!/^\s*-?\d+\s*$/.test(v)) throw new Refusal(400, '$top and $skip are whole numbers');
      return parseInt(v, 10);
    };
    const top = int('$top', DEFAULT_TOP);
    const skip = int('$skip', 0);
    if (top < 0 || skip < 0) throw new Refusal(400, '$top and $skip are zero or more');
    const expand = (q.get('$expand') ?? '').split(',').map((e) => e.trim()).filter(Boolean);
    if (expand.some((e) => e.includes('(') || e.includes('/'))) throw new Refusal(400, '$expand: the stand-in expands navigation properties one level, without options');
    return { top: Math.min(top, MAX_TOP), skip, count: (q.get('$count') ?? '').toLowerCase() === 'true',
      filter: parseFilter(q.get('$filter')), expand, orderby: (q.get('$orderby') ?? '').trim(),
      select: (q.get('$select') ?? '').split(',').map((s) => s.trim()).filter(Boolean),
      dataArray: (q.get('$resultFormat') ?? '') === 'dataArray' };
  }

  private nextLink(c: Ctx, o: Opts, more: boolean): string | null {
    if (!more) return null;
    const params = new Map(c.q);
    params.set('$top', String(o.top));
    params.set('$skip', String(o.skip + o.top));
    const enc = (v: string) => encodeURIComponent(v).replace(/%2C/g, ',').replace(/%24/g, '$').replace(/%2F/g, '/')
      .replace(/%3A/g, ':').replace(/%28/g, '(').replace(/%29/g, ')');
    return `${c.base}${c.rel}?` + [...params].map(([k, v]) => `${k}=${enc(v)}`).join('&');
  }

  private collection(c: Ctx, items: Record<string, unknown>[], o: Opts): Record<string, unknown> {
    let xs = items.filter((x) => matches(x, o.filter));
    if (o.orderby) {
      const m = /^(@?iot\.id|id|name|properties\/\w+)(?:\s+(asc|desc))?$/.exec(o.orderby);
      if (!m) throw new Refusal(400, `$orderby '${o.orderby}' is not offered here`);
      const key = ['id', '@iot.id', 'iot.id'].includes(m[1]) ? 'id' : m[1];
      const val = (x: Record<string, unknown>) => at(x, key) as number | string | undefined;
      xs = [...xs].sort((a, b) => {
        const va = val(a);
        const vb = val(b);
        if ((va == null) !== (vb == null)) return va == null ? 1 : -1;
        if (va == null || vb == null) return 0;
        return va < vb ? -1 : va > vb ? 1 : 0;
      });
      if (m[2] === 'desc') xs.reverse();
    }
    const total = xs.length;
    const out: Record<string, unknown> = {};
    if (o.count) out['@iot.count'] = total;
    const nl = this.nextLink(c, o, total > o.skip + o.top);
    if (nl) out['@iot.nextLink'] = nl;
    out.value = xs.slice(o.skip, o.skip + o.top);
    return out;
  }

  // --- lookups -----------------------------------------------------------------------------------------
  private thing(c: Ctx, tid: number): SystemRec {
    const s = this.store.systems.get(tid);
    if (!s || !c.access.reads(s)) throw new Refusal(404, 'Not Found'); // absent, whether or not it exists (FR-93)
    return s;
  }

  private stream(c: Ctx, kind: 'ds' | 'md', did: number): DatastreamRec {
    const d = this.store.datastreams.get(did);
    if (!d || d.kind !== kind || !this.srv().served(d) || !c.access.reads(this.store.systems.get(d.system))) throw new Refusal(404, 'Not Found');
    return d;
  }

  /** A stream to write to: one with every output switched off still takes its model's observations (FR-52). */
  private streamAny(c: Ctx, kind: 'ds' | 'md', did: number): DatastreamRec {
    const d = this.store.datastreams.get(did);
    if (!d || d.kind !== kind || !c.access.reads(this.store.systems.get(d.system))) throw new Refusal(404, 'Not Found');
    return d;
  }

  private cap(c: Ctx, cid: number): ControlstreamRec {
    const x = this.store.controlstreams.get(cid);
    if (!x || !c.access.reads(this.store.systems.get(x.system))) throw new Refusal(404, 'Not Found');
    return x;
  }

  private task(c: Ctx, kid: number): CommandRec {
    const k = this.store.commands.get(kid);
    if (!k) throw new Refusal(404, 'Not Found');
    this.cap(c, k['controlstream@id']);
    return k;
  }

  private refId(body: unknown, name: string, required = true): number | null {
    const v = isObj(body) ? body[name] : undefined;
    if (v === undefined || v === null) {
      if (required) throw new Refusal(400, `Missing required property '${name}'`);
      return null;
    }
    if (!isObj(v) || typeof v['@iot.id'] !== 'number' || !Number.isInteger(v['@iot.id'])) {
      throw new Refusal(400, `${name}: a reference {"@iot.id": n} to an existing entity is needed here`);
    }
    return v['@iot.id'] as number;
  }

  private need(body: unknown, names: string[], entity: string): asserts body is Record<string, unknown> {
    for (const n of names) {
      if (!isObj(body) || body[n] === undefined || body[n] === null || body[n] === '') {
        throw new Refusal(400, `Could not parse json. Missing required property '${entity}/${n}'`);
      }
    }
  }

  private jsonBody(c: Ctx): unknown {
    const text = new TextDecoder().decode(c.body);
    if (!text.trim()) return null;
    try {
      return JSON.parse(text);
    } catch {
      throw new Refusal(400, 'Could not parse json.');
    }
  }

  private created(c: Ctx, kind: string, id: number): Reply {
    return { status: 201, headers: [['location', this.selfLink(c, kind, id)]], body: '' };
  }

  // --- GET ------------------------------------------------------------------------------------------------
  private get(c: Ctx, segs: [string, number | null][]): Record<string, unknown> {
    const o = this.options(c);
    const [name, key] = segs[0];
    if (segs.length > 2) throw new Refusal(404, 'Path is not valid: the stand-in serves at most one navigation step');
    const navTo = segs.length === 2 ? segs[1][0] : null;
    if (segs.length === 2 && segs[1][1] !== null) throw new Refusal(404, 'Path is not valid');
    const ac = c.access;
    const st = this.store;
    const invalid = (): never => {
      throw new Refusal(404, 'Path is not valid');
    };
    if (name === 'Things') {
      if (key === null) {
        if (navTo) invalid();
        return this.collection(c, [...st.systems.values()].filter((s) => ac.reads(s)).map((s) => this.thingJson(c, s, o.expand)), o);
      }
      const s = this.thing(c, key);
      if (navTo === null) return this.thingJson(c, s, o.expand);
      if (navTo === 'Datastreams') return this.collection(c, this.streamsOf(s.id, 'ds').map((d) => this.dsJson(c, d, o.expand)), o);
      if (navTo === 'MultiDatastreams') return this.collection(c, this.streamsOf(s.id, 'md').map((d) => this.dsJson(c, d, o.expand)), o);
      if (navTo === 'TaskingCapabilities') return this.collection(c, this.capsOf(s.id).map((x) => this.tcJson(c, x, o.expand)), o);
      if (navTo === 'Projects') return this.collection(c, this.projectsOf(c, s).map((p) => this.projectJson(c, p)), o);
      if (navTo === 'Locations' || navTo === 'HistoricalLocations') return this.collection(c, [], o);
      return invalid();
    }
    if (name === 'Datastreams' || name === 'MultiDatastreams') {
      const kind = name === 'MultiDatastreams' ? 'md' : 'ds';
      if (key === null) {
        if (navTo) invalid();
        return this.collection(c, [...st.datastreams.values()].filter((d) => d.kind === kind && this.srv().served(d)
          && ac.reads(st.systems.get(d.system))).map((d) => this.dsJson(c, d, o.expand)), o);
      }
      const d = this.stream(c, kind, key);
      if (navTo === null) return this.dsJson(c, d, o.expand);
      if (navTo === 'Observations') return this.observations(c, d, o);
      if (navTo === 'Thing') return this.thingJson(c, st.systems.get(d.system)!, o.expand);
      if (navTo === 'ObservedProperties' || navTo === 'ObservedProperty') {
        const ops = this.srv().visible(d).fields.filter((f) => f.name !== 'time').map(opJson);
        return navTo === 'ObservedProperties' ? this.collection(c, ops, o) : ops[0];
      }
      return invalid();
    }
    if (name === 'TaskingCapabilities') {
      if (key === null) {
        if (navTo) invalid();
        return this.collection(c, [...st.controlstreams.values()].filter((x) => ac.reads(st.systems.get(x.system)))
          .map((x) => this.tcJson(c, x, o.expand)), o);
      }
      const x = this.cap(c, key);
      if (navTo === null) return this.tcJson(c, x, o.expand);
      if (navTo === 'Tasks') return this.collection(c, [...st.commands.values()].filter((k) => k['controlstream@id'] === x.id).map((k) => this.taskJson(c, k)), o);
      if (navTo === 'Thing') return this.thingJson(c, st.systems.get(x.system)!, o.expand);
      return invalid();
    }
    if (name === 'Tasks') {
      if (key === null) {
        if (navTo) invalid();
        return this.collection(c, [...st.commands.values()].filter((k) => ac.reads(st.systems.get(st.controlstreams.get(k['controlstream@id'])?.system ?? -1)))
          .map((k) => this.taskJson(c, k)), o);
      }
      const k = this.task(c, key);
      if (navTo === null) return this.taskJson(c, k);
      if (navTo === 'TaskingCapability') return this.tcJson(c, st.controlstreams.get(k['controlstream@id'])!);
      return invalid();
    }
    if (name === 'Projects') {
      const ps = [...st.projects.values()].filter((p) => ac.readsProject(p));
      if (key === null) return this.collection(c, ps.map((p) => this.projectJson(c, p)), o);
      const p = ps.find((x) => x.id === key);
      if (!p) throw new Refusal(404, 'Not Found');
      if (navTo === null) return this.projectJson(c, p);
      if (navTo === 'Things') return this.collection(c, [...st.systems.values()].filter((s) => s.projects.includes(p.id) && ac.reads(s)).map((s) => this.thingJson(c, s)), o);
      return invalid();
    }
    if (name === 'FeaturesOfInterest') {
      const fs = [...st.features.values()].filter((f) => ac.globalRoles.has('read') || f.projects.some((p) => {
        const pr = st.projects.get(p);
        return !!pr && ac.readsProject(pr);
      }));
      if (key === null) return this.collection(c, fs.map((f) => this.featureJson(c, f)), o);
      const f = fs.find((x) => x.id === key);
      if (!f) throw new Refusal(404, 'Not Found');
      return this.featureJson(c, f);
    }
    if (ENTITY_SETS.includes(name)) {
      if (key === null) return this.collection(c, [], o); // served, and empty: this system keeps nothing there itself
      throw new Refusal(404, 'Not Found');
    }
    throw new Refusal(404, `Path is not valid: ${name}`);
  }

  /** The indices of a stream's observations that a query asks for, in order (api.obs_query). */
  private obsQuery(d: DatastreamRec, o: Opts): number[] {
    const ser = d.series;
    let t0 = -Infinity;
    let t1 = Infinity;
    let loOpen = false;
    let hiOpen = false;
    const keeps: ((i: number) => boolean)[] = [];
    for (const [path, op, v] of o.filter) {
      if (path === 'phenomenonTime' || path === 'resultTime') {
        if (!isTime(v) || op === 'ne') throw new Refusal(400, `$filter on ${path}: compare it with an ISO 8601 time; ${FILTER_HELP}`);
        const tv = parseIso(v.time);
        if (op === 'ge' || op === 'gt') {
          if (tv > t0 || (tv === t0 && op === 'gt')) [t0, loOpen] = [tv, op === 'gt'];
        } else if (op === 'le' || op === 'lt') {
          if (tv < t1 || (tv === t1 && op === 'lt')) [t1, hiOpen] = [tv, op === 'lt'];
        } else {
          t0 = t1 = tv;
        }
      } else if (path.startsWith('result/') && d.kind === 'ds' && (op === 'eq' || op === 'ne')) {
        const col = path.slice('result/'.length);
        const vals = ser.cols.get(col);
        const ty = ser.types.get(col);
        if (!vals) {
          keeps.push(() => op === 'ne');
          continue;
        }
        const numeric = ty === 'Quantity' || ty === 'Count' || ty === 'Boolean';
        const want = numeric && v !== null && typeof v !== 'object' ? Number(v) : v;
        keeps.push((i) => (vals[i] === want) === (op === 'eq'));
      } else {
        throw new Refusal(400, `$filter on Observations: ${path} ${op} is not offered; the stand-in offers phenomenonTime and resultTime comparisons and result/<member> eq on a Datastream's JSON result`);
      }
    }
    const [i0, i1] = ser.range(t0, t1);
    let idx: number[] = [];
    for (let i = i0; i < i1; i++) {
      const t = ser.t[i];
      if ((loOpen && !(t > t0)) || (hiOpen && !(t < t1))) continue;
      if (keeps.every((k) => k(i))) idx.push(i);
    }
    if (o.orderby) {
      const m = /^(phenomenonTime|resultTime|id|@iot\.id)(?:\s+(asc|desc))?$/.exec(o.orderby);
      if (!m) throw new Refusal(400, `$orderby '${o.orderby}' is not offered on Observations; phenomenonTime, resultTime or id`);
      if (m[1] === 'id' || m[1] === '@iot.id') idx = [...idx].sort((a, b) => ser.seq[a] - ser.seq[b]);
      if (m[2] === 'desc') idx.reverse();
    }
    return idx;
  }

  private observations(c: Ctx, d: DatastreamRec, o: Opts): Record<string, unknown> {
    const all = this.obsQuery(d, o);
    const total = all.length;
    const idx = all.slice(o.skip, o.skip + o.top);
    const rec = this.srv().visible(d);
    const fields = rec.fields.filter((f) => f.name !== 'time');
    const names = fields.map((f) => f.name);
    const cols: Cols = d.series.take(idx, names);
    const times = Array.from(cols.t, (t) => iso(t));
    const ids = idx.map((i) => d.series.seq[i]);
    const values = fields.filter((f) => f.name in cols).map((f) => [f.name, column(f, cols[f.name] as ArrayLike<unknown>)] as const);
    const results: unknown[] = ids.map((_, r) => {
      if (d.kind === 'md') return values.map(([, v]) => v[r]);
      const out: Record<string, unknown> = {};
      for (const [k, v] of values) if (v[r] !== null && v[r] !== undefined) out[k] = v[r];
      return out;
    });
    const kind = d.kind === 'md' ? 'MultiDatastreams' : 'Datastreams';
    const nl = this.nextLink(c, o, total > o.skip + o.top);
    const out: Record<string, unknown> = {};
    if (o.count) out['@iot.count'] = total;
    if (nl) out['@iot.nextLink'] = nl;
    if (o.dataArray) {
      const comps = o.select.length ? o.select : ['id', 'phenomenonTime', 'result'];
      const bad = comps.filter((x) => !['id', '@iot.id', 'phenomenonTime', 'resultTime', 'result'].includes(x));
      if (bad.length) throw new Refusal(400, `$select ${bad[0]} is not offered with dataArray`);
      const src: Record<string, unknown[]> = { id: ids, '@iot.id': ids, phenomenonTime: times, resultTime: times, result: results };
      const arr = ids.map((_, r) => comps.map((x) => src[x][r]));
      const block: Record<string, unknown> = { [`${kind.slice(0, -1)}@iot.navigationLink`]: this.selfLink(c, kind, d.id), components: comps };
      if (o.count) block['dataArray@iot.count'] = arr.length;
      block.dataArray = arr;
      out.value = arr.length ? [block] : [];
      return out;
    }
    out.value = ids.map((id, r) => ({ '@iot.selfLink': this.selfLink(c, 'Observations', id), '@iot.id': id,
      phenomenonTime: times[r], resultTime: times[r], result: results[r] }));
    return out;
  }

  // --- POST ----------------------------------------------------------------------------------------------
  private async post(c: Ctx, segs: [string, number | null][]): Promise<Reply> {
    const body = this.jsonBody(c);
    const [name, key] = segs[0];
    if (segs.length === 1 && key === null) {
      if (name === 'Things') return this.createThing(c, body);
      if (name === 'Datastreams') return this.createStream(c, 'ds', body, null);
      if (name === 'MultiDatastreams') return this.createStream(c, 'md', body, null);
      if (name === 'TaskingCapabilities') return this.createCap(c, body, null);
      if (name === 'Tasks') return this.createTask(c, body, null);
      if (name === 'CreateObservations') return this.createObservations(c, body);
      if (name === 'Observations') {
        const d = isObj(body) && 'MultiDatastream' in body ? this.streamAny(c, 'md', this.refId(body, 'MultiDatastream')!)
          : this.streamAny(c, 'ds', this.refId(body, 'Datastream')!);
        return this.created(c, 'Observations', this.observe(c, d, body));
      }
      throw new Refusal(ENTITY_SETS.includes(name) ? 405 : 404, `the stand-in does not create ${name}: clients create them inline`);
    }
    if (segs.length === 2 && key !== null && segs[1][1] === null) {
      const to = segs[1][0];
      if (name === 'Things' && (to === 'Datastreams' || to === 'MultiDatastreams')) return this.createStream(c, to === 'MultiDatastreams' ? 'md' : 'ds', body, key);
      if (name === 'Things' && to === 'TaskingCapabilities') return this.createCap(c, body, key);
      if ((name === 'Datastreams' || name === 'MultiDatastreams') && to === 'Observations') {
        const d = this.streamAny(c, name === 'MultiDatastreams' ? 'md' : 'ds', key);
        return this.created(c, 'Observations', this.observe(c, d, body));
      }
      if (name === 'TaskingCapabilities' && to === 'Tasks') return this.createTask(c, body, key);
    }
    throw new Refusal(405, 'POST is not allowed here');
  }

  private createThing(c: Ctx, body: unknown): Reply {
    this.need(body, ['name', 'description'], 'Thing');
    const props = isObj(body.properties) ? body.properties : {};
    const uid = props.uid;
    if (typeof uid !== 'string' || !uid.startsWith(URN)) throw new Refusal(400, 'a Thing here carries properties/uid, a urn:x-barge: unique id (§6)');
    const pids: number[] = [];
    for (const p of (Array.isArray(body.Projects) ? body.Projects : [])) {
      if (!isObj(p) || typeof p['@iot.id'] !== 'number' || !this.store.projects.has(p['@iot.id'])) {
        throw new Refusal(400, 'Projects: references {"@iot.id": n} to existing Projects');
      }
      pids.push(p['@iot.id']);
    }
    // FROST's Projects rule: a new Thing names its Projects, and the account creates in each of them.
    if (!pids.length || !pids.every((p) => c.access.roles(p).has('create'))) throw new Refusal(403, 'this account may not create a Thing in these Projects');
    const parent = props.parent;
    if (parent !== undefined && parent !== null && typeof parent !== 'string') throw new Refusal(400, "properties/parent is the parent's uid");
    const extra = Object.fromEntries(Object.entries(props).filter(([k]) => !['uid', 'parent', 'definition', 'assetType'].includes(k)));
    const s = this.store.createSystem(uid, String(body.name), String(body.description), (props.definition as string) || SOSA + 'System',
      (props.assetType as string) || 'Process', (parent as string | undefined) ?? null, c.account.user, pids, extra);
    return this.created(c, 'Things', s.id);
  }

  /** The record a MultiDatastream carries: properties/fields, checked against its ObservedProperties, types and units. */
  private fieldsOfMd(body: Record<string, unknown>): Component[] {
    const ops = body.ObservedProperties;
    const types = body.multiObservationDataTypes;
    const uoms = body.unitOfMeasurements;
    if (!Array.isArray(ops) || !Array.isArray(types) || !Array.isArray(uoms) || !ops.length) {
      throw new Refusal(400, 'a MultiDatastream needs ObservedProperties, multiObservationDataTypes and unitOfMeasurements');
    }
    if (!(ops.length === types.length && types.length === uoms.length)) {
      throw new Refusal(400, `Size of list of unitOfMeasurements (${uoms.length}) is not equal to size of multiObservationDataTypes (${types.length})`);
    }
    const props = isObj(body.properties) ? body.properties : {};
    let fields = props.fields as Component[] | undefined;
    if (fields === undefined) {
      fields = ops.map((op, i) => ({ type: TYPE_OF[types[i] as string] ?? 'Text', name: (isObj(op) && op.name as string) || `field${i}`,
        definition: (isObj(op) && op.definition as string) || '' }));
    }
    if (!Array.isArray(fields) || fields.length !== types.length) throw new Refusal(400, 'properties/fields names one SWE Common field per ObservedProperty');
    fields.forEach((f, i) => {
      if (!isObj(f) || !FIELD_TYPES.has(f.type as string) || !f.name) throw new Refusal(400, `properties/fields: ${JSON.stringify(f)} is not a SWE Common field of a supported type`);
      if (OBS_TYPE[f.type] !== types[i]) throw new Refusal(400, `field ${f.name}: its type ${f.type} is not ${String(types[i]).split('/').pop()}`);
    });
    return fields;
  }

  /** FROST's Projects rule for a new Sensor or Actuator (made inline): it names Projects the account creates in. */
  private procedureProjects(c: Ctx, ent: unknown, entity: string): void {
    if (!isObj(ent) || '@iot.id' in ent) return;
    const pids = (Array.isArray(ent.Projects) ? ent.Projects : []).filter(isObj).map((p) => p['@iot.id']);
    if (!pids.length || !pids.every((p) => typeof p === 'number' && this.store.projects.has(p) && c.access.roles(p).has('create'))) {
      throw new Refusal(403, `a new ${entity} names Projects this account creates in`);
    }
  }

  private createStream(c: Ctx, kind: 'ds' | 'md', body: unknown, thingId: number | null): Reply {
    const entity = kind === 'md' ? 'MultiDatastream' : 'Datastream';
    this.need(body, ['name', 'description', 'observationType'], entity);
    const s = this.thing(c, thingId ?? this.refId(body, 'Thing')!);
    if (body.Sensor === undefined || body.Sensor === null) throw new Refusal(400, `Could not parse json. Missing required property '${entity}/Sensor'`);
    const props = isObj(body.properties) ? body.properties : {};
    const out = props.outputName;
    if (typeof out !== 'string' || !out) throw new Refusal(400, 'properties/outputName names the stream here (§6)');
    let fields: Component[];
    if (kind === 'md') {
      if (body.observationType !== COMPLEX) throw new Refusal(400, "a MultiDatastream's observationType is OM_ComplexObservation");
      fields = this.fieldsOfMd(body);
    } else {
      if (body.ObservedProperty == null || body.unitOfMeasurement == null) throw new Refusal(400, 'a Datastream needs an ObservedProperty and a unitOfMeasurement');
      const rs = props.resultSchema;
      if (!isObj(rs) || !Array.isArray(rs.fields) || !rs.fields.length) {
        throw new Refusal(400, 'a Datastream here carries properties/resultSchema, the SWE Common DataRecord of its JSON result (docs/sta-subset.md)');
      }
      fields = rs.fields as Component[];
      for (const f of fields) {
        if (!isObj(f) || !FIELD_TYPES.has(f.type as string) || !f.name) throw new Refusal(400, `properties/resultSchema: ${JSON.stringify(f)} is not a supported SWE Common field`);
      }
    }
    if (!c.access.createsUnder(s)) throw new Refusal(403, 'this account may not create under this Thing');
    this.procedureProjects(c, body.Sensor, 'Sensor');
    const rec: DataRecord = { type: 'DataRecord', name: 'record', label: String(body.name), fields: [
      { type: 'Time', name: 'time', label: 'Phenomenon time', definition: 'http://www.opengis.net/def/property/OGC/0/SamplingTime' }, ...fields] };
    const d = this.store.createDatastream(s.id, out, String(body.name), rec, c.account.user, kind, String(body.description));
    return this.created(c, kind === 'md' ? 'MultiDatastreams' : 'Datastreams', d.id);
  }

  private createCap(c: Ctx, body: unknown, thingId: number | null): Reply {
    this.need(body, ['name', 'description', 'taskingParameters'], 'TaskingCapability');
    const s = this.thing(c, thingId ?? this.refId(body, 'Thing')!);
    if (body.Actuator === undefined || body.Actuator === null) throw new Refusal(400, "Could not parse json. Missing required property 'TaskingCapability/Actuator'");
    const tp = body.taskingParameters;
    if (!isObj(tp) || !Array.isArray(tp.fields)) throw new Refusal(400, 'taskingParameters is a SWE Common DataRecord');
    const props = isObj(body.properties) ? body.properties : {};
    const name = props.inputName;
    if (typeof name !== 'string' || !name) throw new Refusal(400, 'properties/inputName names the capability here (§6)');
    if (!c.access.createsUnder(s)) throw new Refusal(403, 'this account may not create under this Thing');
    this.procedureProjects(c, body.Actuator, 'Actuator');
    const x = this.store.createControlstream(s.id, name, String(body.name), tp as unknown as DataRecord, c.account.user, String(body.description));
    return this.created(c, 'TaskingCapabilities', x.id);
  }

  private createTask(c: Ctx, body: unknown, capId: number | null): Reply {
    const x = this.cap(c, capId ?? this.refId(body, 'TaskingCapability')!);
    const params = isObj(body) ? body.taskingParameters : undefined;
    if (!isObj(params)) throw new Refusal(400, "Could not parse json. Missing required property 'Task/taskingParameters'");
    const thing = this.store.systems.get(x.system)!;
    if (!c.access.tasks(thing)) throw new Refusal(403, 'this account may not task this capability');
    const k: CommandRec = { id: this.store.ids.next('task'), 'controlstream@id': x.id,
      creationTime: new Date(Math.round(this.rt.real() * 1000)).toISOString(), parameters: params, sender: c.account.user };
    this.store.commands.set(k.id, k);
    const msg = this.taskJson(c, k);
    this.rt.publish(`v1.1/TaskingCapabilities(${x.id})/Tasks`, msg, thing, k);
    this.rt.publish('v1.1/Tasks', msg, thing);
    return this.created(c, 'Tasks', k.id);
  }

  // --- observations --------------------------------------------------------------------------------------
  private decodeResult(d: DatastreamRec, result: unknown): Record<string, unknown> {
    const types = d.schema.fields.filter((f) => f.name !== 'time').map((f) => [f.name, f.type] as const);
    const ty = new Map(types);
    if (d.kind === 'md') {
      const served = this.srv().visible(d).fields.filter((f) => f.name !== 'time').map((f) => f.name);
      if (!Array.isArray(result)) throw new Refusal(400, "a MultiDatastream's result is an array, one value per ObservedProperty");
      const names = types.map(([n]) => n);
      // A stream with outputs switched off takes its full record (FR-52); or the record as served.
      const order = result.length === names.length ? names : result.length === served.length ? served : null;
      if (!order) throw new Refusal(400, `the result has ${result.length} values; the MultiDatastream has ${names.length}`);
      return Object.fromEntries(order.map((n, i) => [n, decode(n, ty.get(n)!, result[i])]));
    }
    if (!isObj(result)) throw new Refusal(400, "this Datastream's result is a JSON object (its properties/resultSchema)");
    const row: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(result)) {
      if (!ty.has(k)) throw new Refusal(400, `result member ${k} is not in the Datastream's properties/resultSchema`);
      row[k] = decode(k, ty.get(k)!, v);
    }
    return row;
  }

  private observe(c: Ctx, d: DatastreamRec, body: unknown): number {
    if (!isObj(body)) throw new Refusal(400, 'Could not parse json: an Observation is one JSON object');
    const thing = this.store.systems.get(d.system)!;
    if (!c.access.createsUnder(thing)) throw new Refusal(403, 'this account may not create observations here');
    const t = body.phenomenonTime;
    if (typeof t !== 'string') throw new Refusal(400, "Could not parse json. Missing required property 'Observation/phenomenonTime'");
    const fid = this.refId(body, 'FeatureOfInterest', false);
    if (fid === null || !this.store.features.has(fid)) {
      throw new Refusal(400, 'an Observation needs its FeatureOfInterest ({"@iot.id": n}): the Thing has no Location to make one from');
    }
    let tt: number;
    try {
      tt = parseIso(t.split('/')[0]);
    } catch (e) {
      throw new Refusal(400, `phenomenonTime: ${(e as Error).message}`);
    }
    if (!('result' in body)) throw new Refusal(400, "Could not parse json. Missing required property 'Observation/result'");
    const oid = this.store.appendRow(d, tt, this.decodeResult(d, body.result));
    if (this.rt.hub.subscribers.length !== undefined) { // published on MQTT, as FROST publishes every new observation
      const kind = d.kind === 'md' ? 'MultiDatastreams' : 'Datastreams';
      const obs = { '@iot.selfLink': this.selfLink(c, 'Observations', oid), '@iot.id': oid, phenomenonTime: iso(tt),
        resultTime: iso(tt), result: body.result };
      this.rt.publish(`v1.1/${kind}(${d.id})/Observations`, obs, thing);
      this.rt.publish('v1.1/Observations', obs, thing);
    }
    return oid;
  }

  /** FROST's CreateObservations: many observations in one POST, a dataArray per (Multi)Datastream; 201 with one
   * selfLink (or "error") per row. */
  private createObservations(c: Ctx, body: unknown): Reply {
    if (!Array.isArray(body)) throw new Refusal(400, 'CreateObservations takes a JSON array of dataArray blocks');
    const out: string[] = [];
    for (const block of body) {
      if (!isObj(block)) throw new Refusal(400, 'a dataArray block is a JSON object');
      const d = 'MultiDatastream' in block ? this.streamAny(c, 'md', this.refId(block, 'MultiDatastream')!)
        : this.streamAny(c, 'ds', this.refId(block, 'Datastream')!);
      const comps = block.components;
      const rows = block.dataArray;
      if (!Array.isArray(comps) || !Array.isArray(rows)) throw new Refusal(400, 'a dataArray block has components and dataArray');
      for (const r of rows) {
        if (!Array.isArray(r) || r.length !== comps.length) {
          out.push('error');
          continue;
        }
        const ob: Record<string, unknown> = Object.fromEntries(comps.map((k, i) => [k as string, r[i]]));
        if ('FeatureOfInterest/id' in ob) {
          ob.FeatureOfInterest = { '@iot.id': ob['FeatureOfInterest/id'] };
          delete ob['FeatureOfInterest/id'];
        }
        try {
          out.push(this.selfLink(c, 'Observations', this.observe(c, d, ob)));
        } catch (e) {
          if (e instanceof Refusal && e.status !== 403) out.push('error');
          else throw e;
        }
      }
    }
    return json(out, 201);
  }

  // --- MQTT over HTTP (§9.2) ------------------------------------------------------------------------------
  private mqtt(c: Ctx): Reply {
    const topic = c.q.get('topic') ?? '';
    if (!MQTT_TOPIC.test(topic)) {
      throw new Refusal(400, 'topic: v1.1/TaskingCapabilities(<id>)/Tasks, v1.1/(Multi)Datastreams(<id>)/Observations, v1.1/Tasks or v1.1/Observations');
    }
    const stream = new PushStream();
    const s = this.rt.hub.subscribe(new Subscription(topic, c.account, c.model, stream)); // registered before the answer
    stream.onCancel = () => this.rt.hub.unsubscribe(s);
    return { status: 200, headers: [['content-type', NDJSON], ['cache-control', 'no-store']], body: '', stream };
  }

  /**
   * The demonstrator's referee (scaffolding, FR-37). The stand-in has none: the manifest (the ground truth) is written
   * by the Python world generator, so every score is null (FR-06e).
   */
  private referee(c: Ctx, kind: string): Reply {
    this.jsonBody(c);
    if (kind === 'changes') return json({ boundary_recall: null, boundary_precision: null, front_recall: null, scored_by: 'stand-in: not scored' });
    if (kind === 'clusters') return json({ ari_air_mass: null, ari_reach_kind: null, scored_by: 'stand-in: not scored' });
    throw new Refusal(404, `the referee scores changes and clusters, not ${kind}`);
  }
}

function opJson(f: Component): Record<string, unknown> {
  return { name: f.name, definition: f.definition ?? '', description: f.label ?? f.name };
}
