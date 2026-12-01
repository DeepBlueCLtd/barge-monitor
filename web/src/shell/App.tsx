// The demonstrator shell (§9.1): top bar with title, subtitle and controls;
// the stacked flowchart on the left with status and key below it; the detail
// panel on the right. The shell frames the system and is not a component.
// With `?hand-made` it opens on the adoption opening (SRD §9.8): only the title in the
// top bar, and nothing started until the viewer adopts (FR-122). The back end starts at the
// Adopt click, while the cards merge; the flowchart stays on screen, and the named startup
// steps show in its status box until the server answers (FR-125, NFR-10a, D-360).
import { useEffect, useState } from 'react';
import { clientSession } from '../client/session';
import { STARTUP_BUDGET_MS } from '../config';
import { DetailPanel } from '../detail/DetailPanel';
import { ControlPanel } from './ControlPanel';
import { activeDemo } from './demos';
import { DemoBanner, DemoMenu } from './Demos';
import { Flowchart } from './Flowchart';
import { opening } from './opening';
import { runtime } from './runtime';
import { selectComponent, unrevealAll } from './selection';
import { sketchEnabled } from './sketch';
import type { StepState } from './startup';
import { useStore } from './store';
import { DRAW_SPEEDS, DrawSpeed, system } from './system';

const TITLE = 'Canal barge weather demonstrator';
/** FR-06h: the notice under the title in stand-in mode, word for word. */
export const STANDIN_NOTICE = 'Running the JavaScript stand-in: the architecture, interface and messages are the real design; the models’ results are illustrative.';

export function App() {
  const progress = useStore(runtime.progress);
  const phase = useStore(opening.phase);
  const failure = useStore(runtime.failure);

  useEffect(() => {
    document.documentElement.classList.toggle('sketch-off', !sketchEnabled);
    const start = () => {
      runtime.start().catch((e) => runtime.failure.set(String(e?.message ?? e)));
    };
    // FR-122: in the adoption opening the back end does not start (no worker, no relay) until
    // the viewer adopts; it then starts at once, while the cards merge (D-360). Without the flag
    // it starts at load (FR-77).
    if (opening.phase.value === 'off') start();
    else opening.onAdopt(start);
  }, []);
  useEffect(() => {
    if (progress.stage === 'error') runtime.failure.set(progress.detail);
  }, [progress]);

  // FR-15: the flowchart becomes available when the server answers, Mission A imported silently.
  // Until then the top bar is shown with its controls disabled, each saying why (FR-125a).
  const ready = progress.stage === 'ready';
  // FR-122: before hand-over, the opening: the title alone in the top bar, the flowchart and its panel.
  // D-360: in a session that began on the opening the flowchart is never replaced by the startup page: the
  // same <Main> stays mounted from the opening through the merge to a started back end, and the startup's
  // named steps show in its status box. Only a load without the flag shows the startup page.
  if (phase !== 'off') {
    return (
      <div className="shell" data-opening={phase}>
        {opening.active ? <OpeningTopBar /> : <TopBar ready={ready} />}
        <Main key="main" />
      </div>
    );
  }
  return (
    <div className="shell" data-opening={phase}>
      <TopBar ready={ready} />
      {ready ? <Main /> : <Loading pct={progress.pct} detail={progress.detail} failure={failure} />}
    </div>
  );
}

/**
 * FR-122: in the opening the top bar holds the title only: no control and no stand-in notice in the page. The lines
 * below the title are kept empty, not removed, so the top bar keeps its height and the flowchart does not rescale
 * when the controls and the notice appear at hand-over.
 */
function OpeningTopBar() {
  return (
    <header className="topbar">
      <div className="brand">
        <h1>{TITLE}</h1>
        <p className="subtitle placeholder" aria-hidden="true">&nbsp;</p>
        {runtime.kind === 'standin' && <p className="standin-notice placeholder" aria-hidden="true">&nbsp;</p>}
      </div>
    </header>
  );
}

const STEP_MARK: Record<StepState, string> = { pending: '○', active: '…', done: '✓', failed: '✗' };

function Loading({ pct, detail, failure }: { pct: number; detail: string; failure: string | null }) {
  const steps = useStore(runtime.startup.steps);
  const stall = useStore(runtime.startup.stall);
  return (
    <main className="startup" role="status" aria-live="polite">
      <p className="fiction">A fictional canal, fictional places and synthetic weather: a system and architecture demonstrator, not a weather or navigation product.</p>
      {/* NFR-10a: the loading progress names each step in turn. */}
      <ol className="steps" data-testid="startup-steps" aria-label="Startup steps">
        {steps.map((s) => (
          <li key={s.id} className={`step ${s.state}`} data-testid={`step-${s.id.replace(' ', '-')}`} data-state={s.state}
            aria-current={s.state === 'active' ? 'step' : undefined}>
            <span className="mark" aria-hidden="true">{STEP_MARK[s.state]}</span>
            <b>{s.id}</b>: {s.what}
          </li>
        ))}
      </ol>
      {stall && (
        <div className="stall" role="alert" data-testid="stall" data-step={stall.step}>
          <p><b>{stall.message}</b></p>
          <p>What you can do:</p>
          <ul>{stall.advice.map((a) => <li key={a}>{a}</li>)}</ul>
          <button className="btn" onClick={() => location.reload()} data-testid="stall-reload">Reload</button>
        </div>
      )}
      {failure && !stall?.failed ? <p className="error">Could not start: {failure}</p> : !failure && (
        <>
          <progress max={100} value={pct} aria-label="Loading" />
          <p data-testid="progress">{detail}</p>
          <p className="hint">Everything runs in this tab. The {runtime.kind === 'python' ? 'Python back end (Pyodide)' : 'JavaScript stand-in'} is
            starting the data server, whose CSV importer imports Mission A from the data folder before the server answers. The flowchart
            opens when it has (budget {STARTUP_BUDGET_MS / 1000} s).</p>
        </>
      )}
    </main>
  );
}

/**
 * Why a top-bar control cannot act yet (FR-125a, docs/v4-interfaces.md §13.7): in its
 * `title`, and to assistive technology through `aria-describedby`. Null when it can act.
 */
function useReason(ready: boolean): string | null {
  const steps = useStore(runtime.startup.steps);
  const stall = useStore(runtime.startup.stall);
  void steps;
  void stall;
  return ready ? null : runtime.startup.reason() ?? 'Starting';
}

const REASON_ID = 'control-reason';

/** Props that disable a control and say why, or nothing when it can act. */
function disabledBy(reason: string | null) {
  return reason ? { disabled: true, title: reason, 'aria-describedby': REASON_ID } : {};
}

function TopBar({ ready }: { ready: boolean }) {
  const control = useStore(runtime.control);
  const [drawer, setDrawer] = useState(false);
  const reason = useReason(ready);
  const off = disabledBy(reason);
  return (
    <>
      <header className="topbar">
        <div className="brand">
          <h1>{TITLE}</h1>
          <p className="subtitle">Architecture view · click a component or a message to see it on the right</p>
          {runtime.kind === 'standin' && <p className="standin-notice" data-testid="standin-notice">{STANDIN_NOTICE}</p>}
        </div>
        <nav className="controls" aria-label="Controls" data-testid="controls">
          {/* D-362: the system's own Pause and slow motion. The display client's replay bar is the only replay control. */}
          <SystemControls />
          {/* FR-46, FR-75: discard all client state, credentials included; un-reveal. §9.1: Restart client and Restart server are here, in the top bar. */}
          <button className="btn" data-testid="restart-client" onClick={() => {
            clientSession.restart();
            unrevealAll();
            selectComponent(null);
          }} {...off}>Restart client</button>
          <button className={`btn${control?.pending ? ' attention' : ''}`} data-testid="restart-server" onClick={() => runtime.send('restart-server')}
            title={control?.pending ? 'Field changes are pending until the next server start' : undefined} {...off}>Restart server</button>
          <DemoMenu reason={reason} />
          <button className="btn" onClick={() => setDrawer(!drawer)} aria-expanded={drawer} data-testid="control-panel-toggle" {...off}>Control panel</button>
          <button className="btn" onClick={() => {
            opening.dismissPanel(); // FR-125: the overview closes the opening's savings
            selectComponent(null);
          }} data-testid="overview-button" title="What is adopted, what is written, what is not here" {...off}>Overview</button>
          {/* A quick way back to the pre-FROST stage: reload this page with the adoption opening's flag (§9.8). */}
          <a className="btn" href={customBackendHref()} data-testid="custom-backend-link"
            title="Reload on the opening: the data server written ourselves, before adopting FROST-Server">Custom backend</a>
          {/* FR-125a: why controls are disabled, in sight. A browser shows no tooltip on a disabled button, so a title alone is not enough. */}
          {reason && <p id={REASON_ID} className="control-reason" data-testid="control-reason">{reason}</p>}
        </nav>
        {ready && <DemoBanner />}
      </header>
      {ready && drawer && <ControlPanel onClose={() => setDrawer(false)} />}
    </>
  );
}

const SPEED_LABEL: Record<DrawSpeed, string> = { 1: '1×', 0.5: '½×', 0.25: '¼×' };

/**
 * D-362: Pause or Resume the whole system, and the drawing speed (1×, or slow motion). Available as soon as the top
 * bar's controls appear, the startup after Adopt included, so a rush of messages can be stopped and inspected. Pause
 * waits while a failure demo takes a step (FR-125a: disabled, saying why); a demo resumes the system before each step.
 */
function SystemControls() {
  const paused = useStore(system.paused);
  const speed = useStore(system.speed);
  const demo = useStore(activeDemo);
  const busy = demo?.running || demo?.restoring ? 'Wait: a failure demo is taking a step' : null;
  const pauseOff = busy && !paused ? { disabled: true, title: busy, 'aria-describedby': 'system-reason' } : {};
  return (
    <div className="system-controls" role="group" aria-label="System" data-testid="system-controls">
      <button className={`btn system-pause${paused ? ' attention' : ''}`} aria-pressed={paused} data-testid="system-pause"
        title={paused ? undefined : 'Hold the whole system still: messages stop where they are, nothing is sent until Resume'}
        onClick={() => (paused ? system.resume() : system.pause())} {...pauseOff}>{paused ? '▶ Resume' : '⏸ Pause system'}</button>
      <div className="segmented" role="group" aria-label="Drawing speed" data-testid="draw-speed">
        {DRAW_SPEEDS.map((r) => (
          <button key={r} className={`btn${r === speed ? ' on' : ''}`} aria-pressed={r === speed} onClick={() => system.setSpeed(r)}
            title={r === 1 ? 'Messages in real time' : `Slow motion: messages travel at ${SPEED_LABEL[r]}, and the system waits for the drawing`}
            data-testid={`draw-speed-${r}`}>{SPEED_LABEL[r]}</button>
        ))}
      </div>
      {busy && !paused && <span id="system-reason" className="sr-only">{busy}</span>}
    </div>
  );
}

/** This page with `?hand-made` added, keeping its other parameters (e.g. ?backend=). */
function customBackendHref(): string {
  const params = new URLSearchParams(location.search);
  params.set('hand-made', '');
  return `${location.pathname}?${params.toString().replace('hand-made=', 'hand-made')}${location.hash}`;
}

function Main() {
  return (
    <div className="main">
      <section className="left" aria-label="Architecture">
        <Flowchart />
      </section>
      <DetailPanel />
    </div>
  );
}
