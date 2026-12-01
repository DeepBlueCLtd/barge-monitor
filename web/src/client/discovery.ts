// The handshake (FR-42 to FR-45): after login, standard SensorThings discovery only (the service root, the
// profile Thing, every Thing, every Datastream, MultiDatastream and TaskingCapability), finding resources by
// `properties/uid` and `properties/outputName`, never by identifier. The profile is a template (FR-40a): its
// fixed essentials are checked here; its per-dataset essentials when a dataset is opened (fields.ts).
// Discovery happens only here (FR-44): after an import completes the client repeats it whole.
//
// FR-118: the server's Projects decide what an account sees. A restricted Thing and its datastreams are absent
// from every listing to an account outside their Project (FROST's Projects plugin, §9.3), so the client
// never learns of them: nothing is reported missing and no dataset becomes degraded because of them. A datastream
// that answers 403 or 404 when read is left out too (`refused`), as one gone since the handshake.
//
// A record (several fields) is a MultiDatastream, its result an array in its `properties/fields` order; a log is a
// Datastream whose result is a JSON object described by `properties/resultSchema` (docs/sta-subset.md).
import { ClientHttp, nextPath, Reply, V } from './http';

export interface SweField {
  type: string;
  name: string;
  label?: string;
  definition?: string;
  uom?: { code?: string; href?: string };
  quality?: { href: string }[];
  constraint?: { type?: string; values?: unknown[]; tokens?: unknown[]; intervals?: number[][] } & Record<string, unknown>;
  [k: string]: unknown;
}

export interface Essential {
  id: string;
  label?: string;
  system: string; // uniqueId
  datastream: string; // outputName, or a template with {dataset}
  field: string;
  type: string;
  uom?: string | null;
  resolution?: string;
  views?: string[];
  scope?: 'dataset' | 'fixed';
  kind?: string;
}

export interface Profile {
  id: string;
  title?: string;
  essentials: Essential[];
}

export interface SystemInfo {
  /** The Thing's @iot.id, as text. */
  id: string;
  uid: string;
  label: string;
  assetType: string;
  parent: string | null;
}

export interface DatastreamInfo {
  /** Its path: `MultiDatastreams(n)` for a record, `Datastreams(n)` for a log. */
  id: string;
  kind: 'Datastreams' | 'MultiDatastreams';
  outputName: string;
  systemId: string;
  systemUid: string;
  /** A model's output: its Thing is a process (assetType Process). */
  fromModel: boolean;
  /** Its record's fields, without the time (a MultiDatastream's result is an array in this order). */
  fields: SweField[];
}

export interface ControlStreamInfo {
  /** Its path: `TaskingCapabilities(n)`. */
  id: string;
  inputName: string;
  systemId: string;
  systemUid: string;
  fields: SweField[];
  /** The `status` Datastream of its Thing, where the receiver reports each Task's status (§9.2). */
  status: DatastreamInfo | null;
}

export interface Problem {
  essential: Essential;
  detail: string;
}

export interface Discovery {
  profile: Profile | null;
  /** The server claims the profile: its profile Thing's `properties/claimed` is not false (FR-41). */
  claimed: boolean;
  /** A claimed profile that discovery contradicts: the server is not used (FR-41, AT-08). */
  rejected: string | null;
  /** Fixed essentials missing (FR-45). */
  problems: Problem[];
  systems: Map<string, SystemInfo>;
  datastreams: DatastreamInfo[];
  controlstreams: ControlStreamInfo[];
  /** Schemas fetched so far, by datastream id (the handshake's own, and each dataset's on opening). */
  schemas: Map<string, SweField[]>;
  /** Datastreams the server refused to serve (403, or gone: 404): left out everywhere (FR-118). */
  refused: Set<string>;
  /** The FeatureOfInterest the client's own observations name (FROST needs one). */
  feature: number | null;
}

/** The uid of the Thing whose `properties/profile` is the profile the server declares (FR-41). */
export const PROFILE_UID = 'urn:x-barge:profile';

export const fieldsOf = (schema: any): SweField[] => schema?.recordSchema?.fields ?? schema?.resultSchema?.fields ?? schema?.parametersSchema?.fields ?? schema?.fields ?? [];

export const essentialLabel = (e: Essential) => e.label ?? `${e.datastream}.${e.field}`;

/** The output name an essential names for a dataset (FR-40a). */
export const forDataset = (template: string, dataset: string) => template.replace('{dataset}', dataset);

/** The system, by unique id, among those discovery found. */
export function systemByUid(d: Discovery, uid: string): SystemInfo | null {
  for (const s of d.systems.values()) if (s.uid === uid) return s;
  return null;
}

/** A datastream by its system's unique id and its output name (PR-04). */
export function findDatastream(d: Discovery, uid: string, outputName: string): DatastreamInfo | null {
  return d.datastreams.filter((x) => x.systemUid === uid && x.outputName === outputName).pop() ?? null;
}

export function findControlStream(d: Discovery, uid: string, inputName: string): ControlStreamInfo | null {
  return d.controlstreams.find((x) => x.systemUid === uid && x.inputName === inputName) ?? null;
}

/** A control stream by input name alone, wherever discovery found it (a model's, for example). */
export function findControlStreamByInput(d: Discovery, inputName: string): ControlStreamInfo | null {
  return d.controlstreams.find((x) => x.inputName === inputName) ?? null;
}

/** Usable: listed, and not refused. */
export const readable = (d: Discovery, x: DatastreamInfo) => !d.refused.has(x.id);

/**
 * The full handshake (FR-42). `paced`: each request waits until the one before has been drawn arriving (FR-42a),
 * which the handshake after login does; the handshakes repeated later (after an import, when models' outputs appear,
 * after unreachability) run at the server's speed, so that a dataset opens without the drawn wait (D-368).
 */
export async function handshake(http: ClientHttp, paced = true): Promise<Discovery> {
  http.paced = paced;
  try {
    await http.get(V.slice(0, -1)); // the service root
    // FR-41: the profile is a Thing's properties; an honest server claims it (properties/claimed, true when absent)
    // only while it offers what it names. Unclaimed, it still says which essentials a dataset needs (FR-45).
    const pt: any[] = (await http.get<any>(`${V}Things`, { $filter: `properties/uid eq '${PROFILE_UID}'`, $orderby: 'id asc', $top: '1' }))?.value ?? [];
    const profile: Profile | null = pt[0]?.properties?.profile ?? null;
    const claimed = !!profile && pt[0]?.properties?.claimed !== false;

    const systems = new Map<string, SystemInfo>();
    const things: any[] = await http.all(`${V}Things`, { $orderby: 'id asc' });
    for (const t of things) {
      const id = String(t['@iot.id']);
      const uid = t.properties?.uid ?? '';
      // Two Things with one uid (a client that did not look first): the lowest id is the one (csmodel).
      if ([...systems.values()].some((x) => x.uid === uid)) continue;
      systems.set(id, { id, uid, label: t.name ?? id, assetType: t.properties?.assetType ?? '', parent: t.properties?.parent ?? null });
    }
    const uidOf = (sid: string) => systems.get(sid)?.uid ?? '';
    const datastreams: DatastreamInfo[] = [];
    for (const kind of ['Datastreams', 'MultiDatastreams'] as const) {
      for (const x of await http.all<any>(`${V}${kind}`, { $expand: 'Thing', $orderby: 'id asc' })) {
        const sid = String(x.Thing?.['@iot.id'] ?? '');
        if (!systems.has(sid)) continue;
        const props = x.properties ?? {};
        datastreams.push({ id: `${kind}(${x['@iot.id']})`, kind, outputName: props.outputName ?? x.name, systemId: sid, systemUid: uidOf(sid),
          fromModel: systems.get(sid)?.assetType === 'Process', fields: (kind === 'MultiDatastreams' ? props.fields : props.resultSchema?.fields) ?? [] });
      }
    }
    const controlstreams: ControlStreamInfo[] = (await http.all<any>(`${V}TaskingCapabilities`, { $expand: 'Thing', $orderby: 'id asc' }))
      .filter((c) => systems.has(String(c.Thing?.['@iot.id'] ?? '')))
      .map((c) => {
        const sid = String(c.Thing['@iot.id']);
        return { id: `TaskingCapabilities(${c['@iot.id']})`, inputName: c.properties?.inputName ?? c.name, systemId: sid, systemUid: uidOf(sid),
          fields: fieldsOf(c.taskingParameters), status: datastreams.find((x) => x.systemId === sid && x.outputName === 'status') ?? null };
      });
    const foi: any[] = (await http.get<any>(`${V}FeaturesOfInterest`, { $orderby: 'id asc', $top: '1' }))?.value ?? [];
    const d: Discovery = { profile, claimed, rejected: null, problems: [], systems, datastreams, controlstreams,
      schemas: new Map(datastreams.map((x) => [x.id, x.fields])), refused: new Set(), feature: foi[0]?.['@iot.id'] ?? null };

    // The fixed essentials (FR-40a), checked against the profile.
    for (const e of profile?.essentials ?? []) {
      if (e.scope === 'dataset') continue;
      if (e.kind === 'controlstream') {
        const cs = findControlStream(d, e.system, e.datastream);
        const f = cs?.fields.find((x) => x.name === e.field);
        if (!cs) d.problems.push({ essential: e, detail: `tasking capability ${e.datastream} is not offered` });
        else if (!f || f.type !== e.type) d.problems.push({ essential: e, detail: `${e.datastream} has no ${e.type} ${e.field}` });
        continue;
      }
      const ds = findDatastream(d, e.system, e.datastream);
      const f = ds ? d.schemas.get(ds.id)?.find((x) => x.name === e.field) : undefined;
      if (!ds) d.problems.push({ essential: e, detail: `${e.datastream} is not offered` });
      else if (!f) d.problems.push({ essential: e, detail: `${e.datastream} has no field ${e.field}` });
      else if (f.type !== e.type) d.problems.push({ essential: e, detail: `${e.field} is ${f.type}, expected ${e.type}` });
    }
    if (claimed && d.problems.length) {
      d.rejected = `The server claims the declared profile, but its discovery contradicts the claim: ${d.problems.map((p) => `${essentialLabel(p.essential)} (${p.detail})`).join('; ')}.`;
    }
    return d;
  } finally {
    http.paced = false;
  }
}

/**
 * The schema of each datastream given (FR-43): carried by the datastream itself, so known from the handshake. Kept for
 * the callers that ask before opening a dataset; it makes no request.
 */
export async function fetchSchemas(_http: ClientHttp, d: Discovery, list: DatastreamInfo[]): Promise<void> {
  for (const x of list) if (!d.schemas.has(x.id) && !d.refused.has(x.id)) d.schemas.set(x.id, x.fields);
}

/** A capability's parameters (its bounds are in its taskingParameters, FR-27), known from the handshake. */
export async function controlFields(_http: ClientHttp, cs: ControlStreamInfo): Promise<SweField[]> {
  return cs.fields;
}

/**
 * Observations of a datastream as records `{time, field...}` (null for a missing value), in time order, following
 * @iot.nextLink; with `from`/`until` (ISO 8601), only those with from <= phenomenonTime <= until. The reply is the first
 * page's (its status and chain); a 403 or 404 marks the datastream refused (FR-118).
 */
export async function readObservations(http: ClientHttp, d: Discovery | null, ds: DatastreamInfo, from?: string, until?: string,
  order: 'time' | 'made' = 'time'): Promise<Reply<Record<string, unknown>[]>> {
  const names = ds.fields.map((f) => f.name);
  const q: Record<string, string> = { $resultFormat: 'dataArray', $select: 'phenomenonTime,result', $top: '50000',
    $orderby: order === 'time' ? 'phenomenonTime asc' : 'id asc' };
  const cond = [from ? `phenomenonTime ge ${from}` : '', until ? `phenomenonTime le ${until}` : ''].filter(Boolean);
  if (cond.length) q.$filter = cond.join(' and ');
  let path: string | null = `${V}${ds.id}/Observations`;
  let params: Record<string, string> = q;
  let first: Reply | null = null;
  const rows: Record<string, unknown>[] = [];
  while (path) {
    const r: Reply = await http.request('GET', path, params);
    first ??= r;
    if (r.status !== 200) {
      if ((r.status === 403 || r.status === 404) && d) d.refused.add(ds.id);
      return { ...r, body: [] };
    }
    for (const block of r.body?.value ?? []) {
      for (const [pt, res] of block.dataArray ?? []) {
        const rec: Record<string, unknown> = ds.kind === 'MultiDatastreams'
          ? Object.fromEntries(names.map((n, i) => [n, (res as unknown[] | null)?.[i] ?? null]))
          : { ...((res as Record<string, unknown>) ?? {}) };
        rec.time = String(pt).split('/')[0];
        rows.push(rec);
      }
    }
    const next = nextPath(r.body?.['@iot.nextLink']);
    if (!next) break;
    const i = next.indexOf('?');
    path = i < 0 ? next : next.slice(0, i);
    params = Object.fromEntries(new URLSearchParams(i < 0 ? '' : next.slice(i + 1)));
  }
  return { ...first!, body: rows };
}

/** One observation of the client's own (a Favourite saved or removed): a record `{time, field...}` as its result. */
export function observationBody(d: Discovery, ds: DatastreamInfo, rec: Record<string, unknown>): Record<string, unknown> {
  const result = ds.kind === 'MultiDatastreams' ? ds.fields.map((f) => rec[f.name] ?? null)
    : Object.fromEntries(Object.entries(rec).filter(([k]) => k !== 'time'));
  return { phenomenonTime: rec.time, result, ...(d.feature !== null ? { FeatureOfInterest: { '@iot.id': d.feature } } : {}) };
}
