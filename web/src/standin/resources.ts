// The data server's store of entities (backend/barge/store.py): Things, Projects, (Multi)Datastreams,
// TaskingCapabilities, Tasks. Like FROST-Server's database it outlives a server restart (D-11). Identifiers are
// integers, one sequence per entity type as FROST's are: nobody may rely on them; clients find everything by
// properties/uid and properties/outputName (docs/v4-interfaces.md §6, §9.1).
//
// Internally a Thing is still a *system*, a Datastream or MultiDatastream a *datastream* (its `kind`: `ds` has one
// JSON result per observation, `md` an array in its fields' order), a TaskingCapability a *control stream* and a
// Task a *command*, as in the Python reference. Each observation has an insertion sequence, its @iot.id.
import type { Account } from './accounts';
import type { PushStream } from './stream';
import type { Component, DataRecord } from './swe';

export const NUMERIC = new Set(['Quantity', 'Count', 'Boolean']);
export const URN_PREFIX = 'urn:x-barge:';

export type Col = Float64Array | unknown[];
/** Columns of observations: `t` (simulated seconds) and one column per field. */
export type Cols = { t: Float64Array } & Record<string, Col>;

/** Integer identifiers, a counter per entity type. They keep counting across Reset instance (store.Ids). */
export class Ids {
  private n = new Map<string, number>();

  next(kind: string): number {
    const k = (this.n.get(kind) ?? 0) + 1;
    this.n.set(kind, k);
    return k;
  }
}

/** A log is a Datastream with one JSON result per observation; everything else a MultiDatastream (store.log_output). */
export function logOutput(output: string): boolean {
  return ['catalogue', 'status', 'data-of-interest'].includes(output) || output.startsWith('runs__');
}

/** Observations of one stored datastream, kept in phenomenon-time order (store.Series). */
export class Series {
  readonly types = new Map<string, string>();
  t: number[] = [];
  seq: number[] = [];
  readonly cols = new Map<string, unknown[]>();

  constructor(fields: Component[]) {
    for (const f of fields) if (f.name !== 'time') this.types.set(f.name, f.type);
    for (const n of this.types.keys()) this.cols.set(n, []);
  }

  get length(): number {
    return this.t.length;
  }

  appendRow(t: number, values: Record<string, unknown>, seq: number): void {
    let i = this.t.length;
    if (i && t < this.t[i - 1]) i = this.upper(t); // late: in its place, after its equals (stable)
    this.t.splice(i, 0, t);
    this.seq.splice(i, 0, seq);
    for (const [n, ty] of this.types) {
      const v = values[n];
      this.cols.get(n)!.splice(i, 0, NUMERIC.has(ty) || ty === 'Time' ? (v === undefined || v === null ? NaN : v) : v ?? null);
    }
  }

  /** Many observations at once, as columns, in time order after what is there: the importer's bulk write (FR-20a). */
  appendCols(t: ArrayLike<number>, cols: Record<string, ArrayLike<unknown>>, seq0: number): void {
    const n = t.length;
    if (!n) return;
    if (this.t.length && t[0] < this.t[this.t.length - 1]) { // not after what is there: row by row, in place
      for (let i = 0; i < n; i++) {
        const row: Record<string, unknown> = {};
        for (const k of this.types.keys()) row[k] = cols[k]?.[i];
        this.appendRow(t[i], row, seq0 + i);
      }
      return;
    }
    for (let i = 0; i < n; i++) {
      this.t.push(t[i]);
      this.seq.push(seq0 + i);
    }
    for (const [name, ty] of this.types) {
      const out = this.cols.get(name)!;
      const v = cols[name];
      const numeric = NUMERIC.has(ty) || ty === 'Time';
      for (let i = 0; i < n; i++) out.push(v ? v[i] : numeric ? NaN : null);
    }
  }

  private upper(t: number): number {
    let lo = 0;
    let hi = this.t.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (this.t[mid] <= t) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  private lower(t: number): number {
    let lo = 0;
    let hi = this.t.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (this.t[mid] < t) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  range(t0: number, t1: number): [number, number] {
    return [this.lower(t0), this.upper(t1)];
  }

  latest(): number | null {
    if (!this.seq.length) return null;
    let best = 0;
    for (let i = 1; i < this.seq.length; i++) if (this.seq[i] > this.seq[best]) best = i;
    return best;
  }

  span(): [number, number] | null {
    return this.t.length ? [this.t[0], this.t[this.t.length - 1]] : null;
  }

  take(idx: number[], names: string[]): Cols {
    const out: Cols = { t: Float64Array.from(idx, (i) => this.t[i]) };
    for (const n of names) {
      const c = this.cols.get(n);
      if (!c) continue;
      const ty = this.types.get(n)!;
      out[n] = NUMERIC.has(ty) || ty === 'Time' ? Float64Array.from(idx, (i) => c[i] as number) : idx.map((i) => c[i]);
    }
    return out;
  }
}

export interface ProjectRec {
  id: number;
  name: string;
  public: boolean;
  description: string;
}

export interface FeatureRec {
  id: number;
  uid: string;
  name: string;
  description: string;
  projects: number[];
}

export interface SystemRec {
  id: number;
  uid: string;
  label: string;
  description: string;
  feature: string;
  asset: string;
  /** The parent's uid (flat Things, the parent in properties). */
  parent: string | null;
  owner: string | null;
  projects: number[];
  properties: Record<string, unknown>;
}

export interface DatastreamRec {
  id: number;
  kind: 'ds' | 'md';
  system: number;
  outputName: string;
  name: string;
  description: string;
  schema: DataRecord;
  owner: string | null;
  series: Series;
  replaced: boolean;
}

export interface ControlstreamRec {
  id: number;
  system: number;
  inputName: string;
  name: string;
  description: string;
  schema: DataRecord;
  owner: string | null;
  replaced: boolean;
}

export interface CommandRec {
  id: number;
  'controlstream@id': number;
  creationTime: string;
  parameters: Record<string, unknown>;
  sender: string;
}

/** Created entities. Everything is kept across restarts; Reset instance makes a new store that keeps counting
 * identifiers, so that none is reused for something else (FR-50a). */
export class Store {
  constructor(readonly ids: Ids = new Ids()) {}

  readonly projects = new Map<number, ProjectRec>();
  readonly systems = new Map<number, SystemRec>();
  readonly features = new Map<number, FeatureRec>();
  readonly datastreams = new Map<number, DatastreamRec>();
  readonly controlstreams = new Map<number, ControlstreamRec>();
  readonly commands = new Map<number, CommandRec>();
  private seq = 0;

  // --- projects (the Projects plugin, §9.3) ---
  addProject(name: string, isPublic: boolean, description = ''): ProjectRec {
    const old = this.projectByName(name);
    if (old) return old;
    const p: ProjectRec = { id: this.ids.next('project'), name, public: isPublic, description };
    this.projects.set(p.id, p);
    return p;
  }

  projectByName(name: string): ProjectRec | null {
    for (const p of this.projects.values()) if (p.name === name) return p;
    return null;
  }

  addFeature(uid: string, name: string, description = '', projects: number[] = []): FeatureRec {
    for (const f of this.features.values()) if (f.uid === uid) return f;
    const f: FeatureRec = { id: this.ids.next('feature'), uid, name, description, projects: [...projects] };
    this.features.set(f.id, f);
    return f;
  }

  // --- systems ---
  /** The first Thing with this properties/uid (SensorThings keeps it unique only by clients looking up first). */
  systemByUid(uid: string): SystemRec | null {
    for (const s of this.systems.values()) if (s.uid === uid) return s;
    return null;
  }

  /** Inside the server: the Thing with this uid, made if it is not there: [system, created]. */
  addSystem(uid: string, label: string, description = '', feature = 'http://www.w3.org/ns/sosa/System', asset = 'Equipment',
    parent: string | null = null, owner: string | null = null, projects: number[] = [],
    properties: Record<string, unknown> = {}): [SystemRec, boolean] {
    const old = this.systemByUid(uid);
    if (old) return [old, false];
    return [this.createSystem(uid, label, description, feature, asset, parent, owner, projects, properties), true];
  }

  /** Through the API, POST always makes a new Thing, as FROST does. */
  createSystem(uid: string, label: string, description: string, feature: string, asset: string, parent: string | null,
    owner: string | null, projects: number[], properties: Record<string, unknown> = {}): SystemRec {
    const s: SystemRec = { id: this.ids.next('system'), uid, label, description, feature, asset, parent, owner,
      projects: [...projects], properties: { ...properties } };
    this.systems.set(s.id, s);
    return s;
  }

  /** A Thing and its ancestors by properties/parent, nearest first. */
  chain(sid: number | null): SystemRec[] {
    const out: SystemRec[] = [];
    const seen = new Set<number>();
    let cur = sid !== null ? this.systems.get(sid) : undefined;
    while (cur && !seen.has(cur.id)) {
      seen.add(cur.id);
      out.push(cur);
      cur = cur.parent ? this.systemByUid(cur.parent) ?? undefined : undefined;
    }
    return out;
  }

  // --- datastreams and control streams ---
  /** Inside the server: the datastream with this outputName under this Thing, made if it is not there. */
  addDatastream(system: number, outputName: string, name: string, schema: DataRecord, owner: string | null = null,
    kind?: 'ds' | 'md'): [DatastreamRec, boolean] {
    for (const d of this.datastreams.values()) if (d.system === system && d.outputName === outputName) return [d, false];
    return [this.createDatastream(system, outputName, name, schema, owner, kind), true];
  }

  createDatastream(system: number, outputName: string, name: string, schema: DataRecord, owner: string | null = null,
    kind?: 'ds' | 'md', description = ''): DatastreamRec {
    const d: DatastreamRec = { id: this.ids.next('datastream'), kind: kind ?? (logOutput(outputName) ? 'ds' : 'md'),
      system, outputName, name, description, schema, owner, series: new Series(schema.fields), replaced: false };
    this.datastreams.set(d.id, d);
    return d;
  }

  addControlstream(system: number, inputName: string, name: string, schema: DataRecord, owner: string | null = null): [ControlstreamRec, boolean] {
    for (const c of this.controlstreams.values()) if (c.system === system && c.inputName === inputName) return [c, false];
    return [this.createControlstream(system, inputName, name, schema, owner), true];
  }

  createControlstream(system: number, inputName: string, name: string, schema: DataRecord, owner: string | null = null,
    description = ''): ControlstreamRec {
    const c: ControlstreamRec = { id: this.ids.next('controlstream'), system, inputName, name, description, schema, owner,
      replaced: false };
    this.controlstreams.set(c.id, c);
    return c;
  }

  /** The first datastream with this outputName under any Thing with this uid. */
  datastream(systemUid: string, outputName: string): DatastreamRec | null {
    const ids = new Set([...this.systems.values()].filter((s) => s.uid === systemUid).map((s) => s.id));
    for (const d of this.datastreams.values()) if (ids.has(d.system) && d.outputName === outputName) return d;
    return null;
  }

  controlstream(systemUid: string, inputName: string): ControlstreamRec | null {
    const ids = new Set([...this.systems.values()].filter((s) => s.uid === systemUid).map((s) => s.id));
    for (const c of this.controlstreams.values()) if (ids.has(c.system) && c.inputName === inputName) return c;
    return null;
  }

  // --- observations ---
  /** One observation; returns its id. */
  appendRow(d: DatastreamRec, t: number, values: Record<string, unknown>): number {
    d.series.appendRow(t, values, ++this.seq);
    return this.seq;
  }

  /** Rows in bulk, inside the server (FR-20a): the CSV importer's write. */
  appendCols(d: DatastreamRec, t: ArrayLike<number>, cols: Record<string, ArrayLike<unknown>>): void {
    d.series.appendCols(t, cols, this.seq + 1);
    this.seq += t.length;
  }
}

/** One subscription to an MQTT topic (§9.2): each message is one line of its NDJSON stream. */
export class Subscription {
  closed = false;
  constructor(readonly topic: string, readonly account: Account, readonly model: string | null, readonly stream: PushStream) {}

  put(msg: Record<string, unknown>): void {
    this.stream.write(JSON.stringify(msg) + '\n');
  }

  close(): void {
    if (this.closed) return;
    this.closed = true;
    this.stream.end();
  }
}

/** The MQTT broker's part (§9.2): a message on a topic goes to every subscriber at once; without one, nobody. */
export class Hub {
  subs: Subscription[] = [];

  subscribe(s: Subscription): Subscription {
    this.subs.push(s);
    return s;
  }

  unsubscribe(s: Subscription): void {
    s.close();
    this.subs = this.subs.filter((x) => x !== s);
  }

  subscribers(topic: string): Subscription[] {
    return this.subs.filter((s) => s.topic === topic && !s.closed);
  }

  closeAll(): void {
    for (const s of this.subs) s.close();
    this.subs = [];
  }
}
