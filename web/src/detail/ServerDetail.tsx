// Data server panel (FR-72, mockup 3): FROST-Server, with a stand-in here; the SensorThings
// entities that describe this system, per dataset; the importer and workspace Things;
// authentication and Projects; why the standard fits; its gaps; what is not used. Restricted
// entities are absent to a user outside their Project (404; ADR 0011).
import { Fragment } from 'react';
import { runtime } from '../shell/runtime';
import { useStore } from '../shell/store';
import { Counters } from './ComponentDetail';

type Box = { id: string; x: number; y: number; w: number; title: string; sub: string };
const H = 52;

// Coordinates in an 980 x 330 drawing; two columns, Sensing and Models.
const BOXES: Box[] = [
  { id: 'platform', x: 110, y: 22, w: 170, title: 'Collection platform', sub: 'Thing · platform' },
  { id: 'bow', x: 20, y: 100, w: 170, title: 'Bow sensor', sub: 'Thing, its CO₂ analyser a Thing' },
  { id: 'stern', x: 210, y: 100, w: 170, title: 'Stern sensor', sub: 'Thing, its CO₂ analyser a Thing' },
  { id: 'ds-bow', x: 20, y: 178, w: 170, title: 'weather · <dataset>', sub: 'one per dataset' },
  { id: 'ds-stern', x: 210, y: 178, w: 170, title: 'weather · <dataset>', sub: 'one per dataset' },
  { id: 'obs-s', x: 20, y: 256, w: 360, title: 'Observations', sub: 'one per sensor per second · MultiDatastream' },
  { id: 'models', x: 530, y: 22, w: 340, title: 'Models', sub: 'Thing · asset type process' },
  { id: 'cores', x: 530, y: 100, w: 340, title: 'Data cleanse · Summaries · Analysis', sub: 'a Thing each' },
  { id: 'outs', x: 530, y: 178, w: 340, title: 'Output (Multi)Datastreams, per dataset', sub: 'cleaned, summaries, runs · <dataset>' },
  { id: 'obs-m', x: 530, y: 256, w: 340, title: 'Observations', sub: 'each run under its run_id' },
];
const box = (id: string) => BOXES.find((b) => b.id === id)!;
const cx = (b: Box) => b.x + b.w / 2;

/** Orthogonal connectors: parent bottom-centre to child top-centre. */
const LINKS: [string, string][] = [
  ['platform', 'bow'], ['platform', 'stern'], ['bow', 'ds-bow'], ['stern', 'ds-stern'], ['ds-bow', 'obs-s'], ['ds-stern', 'obs-s'],
  ['models', 'cores'], ['cores', 'outs'], ['outs', 'obs-m'],
];

function linkPath(a: Box, b: Box): string {
  const x1 = cx(a), y1 = a.y + H, x2 = b.id === 'obs-s' ? cx(a) : cx(b), y2 = b.y;
  const mid = (y1 + y2) / 2;
  return x1 === x2 ? `M${x1},${y1} V${y2 - 1}` : `M${x1},${y1} V${mid} H${x2} V${y2 - 1}`;
}

const ROLE_WORDS: Record<string, string> = { owner: 'Owner', 'viewer-emissions': 'Viewer with emissions', viewer: 'Viewer (weather only)' };

export function ServerDetail() {
  const st = useStore(runtime.control);
  const datasets = st?.datasets ?? [];
  const models = st?.models ?? [];
  const users = (st?.accounts ?? []).filter((a) => a.kind === 'user');
  const services = (st?.accounts ?? []).filter((a) => a.kind !== 'user');
  return (
    <div className="server-detail" data-testid="detail-server">
      <p className="lede" data-testid="server-osh">The data server is <b>FROST-Server</b>, adopted off the shelf. It cannot run in a browser, so a <b>stand-in</b> serves the same interface here, in {runtime.kind === 'python' ? 'the Python back end' : 'the JavaScript stand-in'}; the same contract suite runs against a stock FROST-Server (AT-32).</p>
      <p className="lede">It describes this system in SensorThings' own terms. Every box below is a standard entity. Each imported file is a dataset with datastreams of its own, so files never mix.</p>
      <div className="cs-diagram">
        <span className="cs-col-label" style={{ left: 20 }}>Sensing</span>
        <span className="cs-col-label" style={{ left: 530 }}>Models</span>
        <svg width="980" height="330" viewBox="0 0 980 330" aria-hidden="true" className="cs-links">
          <defs>
            <marker id="cs-head" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0 L10,5 L0,10 Z" fill="#374151" /></marker>
          </defs>
          {LINKS.map(([a, b]) => <path key={`${a}-${b}`} d={linkPath(box(a), box(b))} fill="none" stroke="#374151" strokeWidth={1.4} markerEnd="url(#cs-head)" />)}
        </svg>
        {BOXES.map((b) => (
          <Fragment key={b.id}>
            <div className="cs-box" style={{ left: b.x, top: b.y + 8, width: b.w, height: H }}>
              <b>{b.title}</b>
              <span>{b.sub}</span>
            </div>
          </Fragment>
        ))}
      </div>
      <h4 className="small-caps">Datasets in the store</h4>
      {datasets.length ? (
        <table className="letters-table" data-testid="server-datasets">
          <thead><tr><th>Dataset</th><th>File</th><th>Its datastreams</th></tr></thead>
          <tbody>{datasets.map((d) => (
            <tr key={d.id} data-dataset={d.id}><td className="mono">{d.id}{d.superseded ? ' (superseded)' : ''}</td><td className="mono">{d.file}</td>
              <td>weather and CO₂ per sensor; {models.map((m) => `${m.label} ${Array.isArray(m.datastreams) ? m.datastreams.filter((x) => x.endsWith(`__${d.id}`)).length : 0}`).join(', ')}</td></tr>
          ))}</tbody>
        </table>
      ) : <p className="hint" data-testid="server-empty">Nothing imported: the store is empty.</p>}
      <h4 className="small-caps">Also used</h4>
      <div className="also" data-testid="server-also">
        <div className="cs-box"><b>CSV importer</b><span>a Thing: catalogue, import tasking capability</span></div>
        <div className="cs-box"><b>Workspaces</b><span>a Thing per analyst: Favourites</span></div>
        <div className="cs-box"><b>Tasking capabilities and Tasks</b><span>delivered over MQTT to the importer and each model</span></div>
      </div>
      <div className="why">
        <h4 className="small-caps">Authentication and permissions</h4>
        <p className="gaps" data-testid="server-auth">Every request and every MQTT subscription needs credentials; without them, <b>401</b>. Accounts and service accounts are FROST-Server's own, and its Projects plugin decides who sees what: a Thing belongs to Projects, and its datastreams, observations, tasking capabilities and tasks follow it. A user outside a Thing's Projects (the CO₂ analysers and every model's restricted Thing, for a weather-only user) finds it <b>absent</b>: not listed, and <b>404</b> by its id (FR-93). No account may read another's workspace. Receivers subscribe to their own tasking capabilities' Tasks.</p>
        <table className="letters-table" data-testid="server-accounts">
          <thead><tr><th>Account</th><th>Role</th></tr></thead>
          <tbody>
            {users.map((a) => <tr key={a.user}><td className="mono">{a.user}</td><td>{ROLE_WORDS[a.role] ?? a.label ?? a.role}</td></tr>)}
            <tr><td className="mono">{services.map((a) => a.user).join(', ') || 'svc-…'}</td><td>service accounts: each creates and appends only under its own systems</td></tr>
          </tbody>
        </table>
        <h4 className="small-caps">Why it fits</h4>
        <ul>
          <li>A platform carrying sensors is a <b>Thing</b> per piece; the CO₂ analysers are Things of their own, so they are restricted whole.</li>
          <li>No position needed: a Thing's <b>Locations are optional</b>.</li>
          <li>Models are <b>Things</b> too, registered by <b>ordinary entity creation</b>, over the same interface the display client reads.</li>
          <li>Import and model settings are <b>Tasks</b>, delivered over MQTT, with their bounds in the tasking capability's parameters; status comes back as observations.</li>
          <li>A restart needs nothing special: while it starts the server <b>answers nothing</b>, and a client that lost it repeats its handshake.</li>
        </ul>
        <p className="gaps" data-testid="server-gaps"><b>Gaps:</b> no standard aggregation, so summaries are datastreams of their own; no standard Task status, so it is reported as observations on the receiver's status datastream; POST always creates, so clients look up before they create; replacing and deleting must be refused by permission (here <b>403</b>); a correlation matrix travels as text; MQTT travels as a stream through the relay here; bulk import writes straight to the database (COPY), with the API as the fallback.</p>
        <p className="gaps" data-testid="server-unused"><b>Not used:</b> Locations and HistoricalLocations, Task feasibility, and replacing or deleting entities.</p>
      </div>
      <h4 className="small-caps">Messages</h4>
      <Counters id="server" />
    </div>
  );
}
