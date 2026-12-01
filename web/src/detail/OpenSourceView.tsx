// The Open Source view of the opening panel (D-365): reached from "Open Source" in the Open Standards view, a short
// account of FROST-Server (what it is, who made it, its licence, who it was made for), then "Adopt", which starts the
// merge (FR-124, D-360). Shown in the panel only: the flowchart and its illustrative traffic are unchanged, and nothing
// starts before Adopt (FR-122). Crisp (VS-18); nothing gold (FR-121); no digits (FR-120, §16).
//
// Facts kept conservative, each from a public source (D-365): FROST-Server's README and LICENSE on GitHub
// (FraunhoferIOSB/FROST-Server). No logo is shown: nothing is fetched from a third party (NFR-06), and none is bundled.
import { opening } from '../shell/opening';

export const OPEN_SOURCE: { head: string; text: string }[] = [
  { head: 'Who made it', text: 'Fraunhofer IOSB, a German applied-research institute, develops it in the open on GitHub. It is the reference implementation of SensorThings at OGC.' },
  { head: 'Who it was made for', text: 'Anyone who publishes sensor data: research projects, environmental agencies and cities run it. It comes ready to run in containers, on PostgreSQL.' },
  { head: 'Licence', text: 'Free to use and to change, under the GNU Lesser General Public License. The source is on GitHub.' },
  { head: 'Here', text: 'It would be our data server: it already does what the subsystems in the table do, so we would not write them. Its Projects plugin decides who sees what.' },
];

export function OpenSourceView() {
  return (
    <div className="standards open-source" data-testid="open-source">
      <div className="open-source-head">
        <p className="standards-lead">FROST-Server is an open-source server for sensor data and the things around it. It implements the OGC SensorThings API.</p>
      </div>
      <dl className="open-source-facts" data-testid="open-source-facts">
        {OPEN_SOURCE.map((f) => (
          <div key={f.head}><dt>{f.head}</dt><dd>{f.text}</dd></div>
        ))}
      </dl>
      <div className="standards-choice" role="group" aria-label="The data server" data-testid="open-source-choice">
        <button className="btn" data-testid="choose-adopt" onClick={() => opening.adopt()}>Adopt</button>
      </div>
    </div>
  );
}
