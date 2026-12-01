// Accounts and roles: the data server's configuration (docs/v4-interfaces.md §9.3; FR-93, FR-102,
// FR-113, FR-114). Identical to backend/barge/accounts.py.
//
// DEMO CREDENTIALS (PR-07). These accounts and passwords exist only in the demonstrator. They are
// labelled as such wherever they appear, and a developed system never ships or pre-populates
// credentials (FR-102). Roles are read on every request: a change takes effect on the next one
// (FR-116, D-151).
//
// Projects (FROST-Server's Projects plugin, §9.3): every Thing is in one or more Projects; an account reads a
// Thing when one of its Projects is public or it holds a role in one of them, and creates under it only with
// `create` there. A role maps onto project roles (`projectRoles`), worked out on every request; deploy/frost/
// configure.py writes the same table into FROST's UserProjectRoles.

export type Role = 'owner' | 'viewer-emissions' | 'viewer' | 'service' | 'service-no-co2';
export const ROLES: Record<Role, string> = {
  owner: 'Owner',
  'viewer-emissions': 'Viewer with emissions',
  viewer: 'Viewer (weather only)',
  service: 'Service (reads CO₂)',
  'service-no-co2': 'Service (no CO₂)',
};
const ROLE_ALIASES: Record<string, Role> = {
  ...Object.fromEntries(Object.keys(ROLES).map((k) => [k, k as Role])),
  ...Object.fromEntries(Object.entries(ROLES).map(([k, v]) => [v.toLowerCase(), k as Role])),
  emissions: 'viewer-emissions', weather: 'viewer', 'weather-only': 'viewer', 'viewer-weather': 'viewer',
};
const CO2_ROLES = new Set<Role>(['owner', 'viewer-emissions', 'service']);
export const SERVICE_PASSWORD = 'svc-demo';

export interface Account {
  user: string;
  password: string;
  role: Role;
  kind: 'user' | 'service';
  component: 'client' | 'importer' | 'models';
}

function demoAccounts(): Map<string, Account> {
  const a: Account[] = [
    { user: 'owner', password: 'demo-owner', role: 'owner', kind: 'user', component: 'client' },
    { user: 'friend', password: 'demo-friend', role: 'viewer', kind: 'user', component: 'client' },
    { user: 'analyst', password: 'demo-analyst', role: 'viewer-emissions', kind: 'user', component: 'client' },
    { user: 'svc-importer', password: SERVICE_PASSWORD, role: 'service', kind: 'service', component: 'importer' },
    { user: 'svc-data-cleanse', password: SERVICE_PASSWORD, role: 'service', kind: 'service', component: 'models' },
    { user: 'svc-summaries', password: SERVICE_PASSWORD, role: 'service', kind: 'service', component: 'models' },
    { user: 'svc-analysis', password: SERVICE_PASSWORD, role: 'service', kind: 'service', component: 'models' },
    { user: 'svc-new-model-1', password: SERVICE_PASSWORD, role: 'service-no-co2', kind: 'service', component: 'models' },
    { user: 'svc-new-model-2', password: SERVICE_PASSWORD, role: 'service-no-co2', kind: 'service', component: 'models' },
  ];
  return new Map(a.map((x) => [x.user, x]));
}

export const USERS = ['owner', 'friend', 'analyst'];
export const MODEL_SERVICES = ['svc-data-cleanse', 'svc-summaries', 'svc-analysis', 'svc-new-model-1', 'svc-new-model-2'];
export const DEMO_PASSWORDS = [...new Set([...demoAccounts().values()].map((a) => a.password))].sort();

export function mayReadCo2(role: Role | null | undefined): boolean {
  return !!role && CO2_ROLES.has(role);
}

/** The Authorization header value for an account. */
export function basic(user: string, password: string): string {
  const bytes = new TextEncoder().encode(`${user}:${password}`);
  let bin = '';
  for (const b of bytes) bin += String.fromCharCode(b);
  return 'Basic ' + btoa(bin);
}

export function passwordOf(user: string): string {
  return demoAccounts().get(user)!.password;
}

/** (user, password) from an `Authorization: Basic` header, or null. */
export function parseBasic(header: string | null | undefined): [string, string] | null {
  if (!header || header.slice(0, 6).toLowerCase() !== 'basic ') return null;
  let text: string;
  try {
    const bin = atob(header.slice(6).trim());
    text = new TextDecoder('utf-8', { fatal: true }).decode(Uint8Array.from(bin, (c) => c.charCodeAt(0)));
  } catch {
    return null;
  }
  const i = text.indexOf(':');
  return i < 0 ? null : [text.slice(0, i), text.slice(i + 1)];
}

export const MODELS = MODEL_SERVICES.map((u) => u.slice(4)); // data-cleanse, summaries, analysis, new-model-1, new-model-2

/** The server's Projects, as its configuration makes them: [name, public, description] (accounts.projects). */
export function projects(): [string, boolean, string][] {
  const out: [string, boolean, string][] = [
    ['public', true, 'The platform, Models and the feature of interest'],
    ['sensors', true, 'The bow and stern sensors'],
    ['emissions-sensors', false, 'The CO₂ analysers (restricted, FR-93)'],
    ['importer', true, 'The CSV importer'],
  ];
  for (const m of MODELS) {
    out.push([`model-${m}`, true, `The model ${m}`]);
    out.push([`model-${m}-restricted`, false, `The model ${m}: outputs derived from CO₂ (restricted, FR-112)`]);
  }
  for (const u of USERS) out.push([`workspace-${u}`, false, `Data of interest saved by ${u} (FR-94)`]);
  return out;
}

/** The roles an account holds in a Project, from its current role (FR-116: read on every request). */
export function projectRoles(acct: Account, project: string): Set<string> {
  const co2 = CO2_ROLES.has(acct.role);
  const user = acct.kind === 'user';
  const S = (...r: string[]) => new Set(r);
  if (project === 'sensors') return acct.user === 'svc-importer' ? S('create') : S();
  if (project === 'emissions-sensors') return acct.user === 'svc-importer' ? S('create', 'read') : co2 ? S('read') : S();
  if (project === 'importer') return acct.user === 'svc-importer' ? S('create') : user ? S('taskcreate') : S();
  if (project.startsWith('workspace-')) return user && project === `workspace-${acct.user}` ? S('create', 'read') : S();
  if (project.startsWith('model-')) {
    const restricted = project.endsWith('-restricted');
    const m = restricted ? project.slice(6, -'-restricted'.length) : project.slice(6);
    if (acct.user === `svc-${m}`) return S('create', 'read');
    if (restricted) return user && co2 ? S('read', 'taskcreate') : co2 ? S('read') : S();
    return user ? S('taskcreate') : S();
  }
  return S();
}

/** FROST's global roles: every account logs in (`user`) and may add ObservedProperties; a service account with CO₂
 * reads everything (`read`). */
export function globalRoles(acct: Account): Set<string> {
  return acct.role === 'service' ? new Set(['user', 'obspropcreate', 'read']) : new Set(['user', 'obspropcreate']);
}

/** The server's account table and user-to-role assignment. Kept across restarts. */
export class Accounts {
  readonly byUser = demoAccounts();

  authenticate(header: string | null | undefined): Account | null {
    const up = parseBasic(header);
    if (!up) return null;
    const a = this.byUser.get(up[0]);
    return a && a.password === up[1] ? a : null;
  }

  setRole(user: string, role: string): Account {
    const a = this.byUser.get(user);
    if (!a) throw new Error(`unknown account '${user}'`);
    const r = ROLE_ALIASES[String(role).trim().toLowerCase()] ?? ROLE_ALIASES[String(role).trim()];
    if (!r) throw new Error(`unknown role '${role}'; roles are ${Object.keys(ROLES).join(', ')}`);
    if ((a.kind === 'user') === (r === 'service' || r === 'service-no-co2')) throw new Error(`${user} is a ${a.kind} account; role ${r} is not for it`);
    a.role = r; // read on every request: it takes effect on the next one (FR-116, D-151)
    return a;
  }

  state() {
    return [...this.byUser.values()].map((a) => ({ user: a.user, role: a.role, kind: a.kind, label: ROLES[a.role] }));
  }
}
