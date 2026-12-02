// The display client's HTTP. Relative URLs only (FR-04): pointing the client at a
// real server is a change of API_BASE alone. The credentials are held here, in
// memory only, and go on every request as Basic authentication (FR-98, interfaces
// §9.3); they are dropped on lock and on restart (FR-46, FR-99), and every request
// in flight is stopped. Every request carries an `x-tap-chain` header so that the
// messages it causes can be found by chain (interfaces §3); it decides nothing.
//
// The server answers as a configured FROST-Server (interfaces §9.1, docs/sta-subset.md):
// SensorThings API 1.1 under v1.1/; a body is read as JSON whenever it is JSON;
// refusals from the authentication filter are HTML, so nothing is read from them but
// the status; there is no instance identifier and no 503.
import { API_BASE } from '../config';
import { drawClock } from '../shell/drawclock';
import { bus, handshakeChains, userChains } from '../shell/messages';
import { system } from '../shell/system';

/** No answer at all: the server is down or starting (§9.1). */
export class NetworkFailure extends Error {}
/** 401: the credentials were refused (FR-101). */
export class Unauthorized extends Error {}
/** The client was locked or restarted while the request was out. */
export class Closed extends Error {}

export class HttpError extends Error {
  constructor(public path: string, public status: number) {
    super(`${path}: HTTP ${status}`);
  }
}

/** The SensorThings API version every path starts with (relative to API_BASE). */
export const V = 'v1.1/';

/** One status report on a Task: an observation on the receiver's `status` Datastream (§9.2). */
export interface StatusReport {
  task: number;
  code: string;
  message?: string;
  /** When it was reported (the observation's phenomenonTime). */
  time?: string;
}

/** Each Task's outcome: its latest status report, by Task id (reports in the order made). */
export function commandOutcomes(reports: StatusReport[]): Map<number, StatusReport> {
  const out = new Map<number, StatusReport>();
  for (const r of reports) out.set(r.task, r);
  return out;
}

/** An absolute @iot.nextLink as a path relative to API_BASE (`v1.1/...`), or null. */
export function nextPath(link: unknown): string | null {
  if (typeof link !== 'string' || !link) return null;
  const i = link.indexOf('/' + V);
  return i >= 0 ? link.slice(i + 1) : null;
}

/** The entity id a `Location` names (`.../Kind(n)`), or null. */
export function locatedId(location: string | null): number | null {
  const m = location ? /\((\d+)\)\/?$/.exec(location) : null;
  return m ? Number(m[1]) : null;
}

export interface Reply<T = any> {
  status: number;
  body: T;
  chain: string;
  /** The `Location` of a created resource (§9.1), if any. */
  location: string | null;
}

let sessions = 0;

function basic(user: string, password: string): string {
  const bytes = new TextEncoder().encode(`${user}:${password}`);
  let bin = '';
  for (const b of bytes) bin += String.fromCharCode(b);
  return 'Basic ' + btoa(bin);
}

/** A body as JSON whenever it is JSON, whatever the Content-Type says (D-196); else the text. */
export function readBody(text: string): any {
  if (!/^\s*[[{]/.test(text)) return text;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

export class ClientHttp {
  closed = false;
  readonly prefix = `dc${++sessions}-`;
  private seq = 0;
  private authorization: string | null;
  /** Requests in flight, so that a lock stops them (FR-99). */
  private inflight = new Set<AbortController>();
  /** True while answering a viewer's action: those requests' chains are marked (gold ring). */
  userAction = false;
  /**
   * True during the handshake (FR-42a, D-89): each request is sent only when the reply to the
   * one before has been drawn arriving, so the flowchart shows the exchange in its true order.
   */
  paced = false;
  /** Every request, as it is sent. */
  onRequest: ((r: { chain: string; method: string; path: string; query: string; handshake: boolean }) => void) | null = null;

  constructor(user: string, password: string) {
    this.authorization = basic(user, password);
  }

  /** Discard the credentials and stop every request (FR-99, FR-46). */
  close() {
    this.closed = true;
    this.authorization = null;
    for (const a of this.inflight) a.abort();
    this.inflight.clear();
  }

  /** True if the chain was started by this display client. */
  owns(chain: string | null | undefined): boolean {
    return !!chain && chain.startsWith(this.prefix);
  }

  /** Wait until a chain's reply has been drawn arriving at the display client (on the drawing clock). */
  private async drawn(chain: string): Promise<void> {
    // With capture off nothing is drawn, so there is nothing to wait for.
    const giveUp = performance.now() + 2500;
    for (;;) {
      if (this.closed) throw new Closed('the display client was locked or restarted');
      const end = bus.replyArrival(chain);
      if (end != null ? drawClock.now() >= end : performance.now() > giveUp) return;
      await new Promise((r) => setTimeout(r, 30));
    }
  }

  async request<T = any>(method: string, path: string, params: Record<string, string> = {}, body?: unknown, ctype = 'application/json'): Promise<Reply<T>> {
    if (this.closed || !this.authorization) throw new Closed('the display client was locked or restarted');
    const q = new URLSearchParams(params).toString();
    const chain = `${this.prefix}${++this.seq}`;
    if (this.userAction) {
      userChains.add(chain);
      if (userChains.size > 500) userChains.delete(userChains.values().next().value!);
    }
    const paced = this.paced;
    if (paced) {
      handshakeChains.add(chain);
      if (handshakeChains.size > 500) handshakeChains.delete(handshakeChains.values().next().value!);
    }
    // D-362: while the demonstrator pauses the system a request waits here, before it enters the relay; in slow motion it
    // waits its turn, so that the drawing keeps up.
    await system.wait();
    if (this.closed || !this.authorization) throw new Closed('the display client was locked or restarted');
    this.onRequest?.({ chain, method, path, query: q, handshake: paced });
    const abort = new AbortController();
    this.inflight.add(abort);
    let r: Response;
    let text: string;
    try {
      r = await fetch(API_BASE + path + (q ? `?${q}` : ''), {
        method,
        headers: { authorization: this.authorization, 'x-tap-chain': chain, ...(body !== undefined ? { 'content-type': ctype } : {}) },
        body: body !== undefined ? JSON.stringify(body) : undefined,
        signal: abort.signal,
        cache: 'no-store',
      });
      text = await r.text();
    } catch {
      this.inflight.delete(abort);
      if (!this.closed) await system.waitPaused();
      if (this.closed) throw new Closed('the display client was locked or restarted');
      throw new NetworkFailure('the server did not answer');
    }
    this.inflight.delete(abort);
    await system.waitPaused(); // D-362: paused, an answer already on its way waits too, before the client reads it
    if (this.closed) throw new Closed('the display client was locked or restarted');
    if (paced) await this.drawn(chain);
    if (r.status === 401) throw new Unauthorized('the name or password was not accepted');
    return { status: r.status, body: readBody(text), chain, location: r.headers.get('location') };
  }

  /** GET; a status other than 200 is an HttpError. */
  async get<T = any>(path: string, params?: Record<string, string>): Promise<T> {
    const r = await this.request<T>('GET', path, params);
    if (r.status !== 200) throw new HttpError(path, r.status);
    return r.body;
  }

  /** GET every entity of a collection, following @iot.nextLink (FR-23). */
  async all<T = any>(path: string, params: Record<string, string> = {}, maxPages = 50): Promise<T[]> {
    const out: T[] = [];
    let p: string | null = path;
    let q: Record<string, string> = { $top: '1000', ...params };
    for (let page = 0; p && page < maxPages; page++) {
      const body: any = await this.get(p, q);
      out.push(...((body?.value ?? []) as T[]));
      const next = nextPath(body?.['@iot.nextLink']);
      if (!next) break;
      const i = next.indexOf('?');
      p = i < 0 ? next : next.slice(0, i);
      q = Object.fromEntries(new URLSearchParams(i < 0 ? '' : next.slice(i + 1)));
    }
    return out;
  }

  /**
   * Send a command (FR-27, AT-39): a Task on a TaskingCapability (`TaskingCapabilities(n)`), every parameter, never
   * waited on. The POST answers at once; the receiver reports its status on its `status` Datastream.
   */
  command(capability: string, parameters: Record<string, unknown>, done?: (r: Reply) => void, failed?: (e: unknown) => void): void {
    this.request('POST', `${V}${capability}/Tasks`, {}, { taskingParameters: parameters }).then((r) => done?.(r), (e) => failed?.(e));
  }
}
