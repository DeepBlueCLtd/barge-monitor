// The demonstrator's ready-made Favourites: twenty windows across the four recordings of the data folder, each
// named after a West Midlands canal destination, with a weather note and tags. They belong to the shell, as the demo
// accounts do (demoAccounts.ts): the display client knows none of them, and is handed them to add to a workspace that
// has never held a favourite. Each names its recording by file; the size, date and sha256 come from the catalogue, so
// that a record is found again when that file is imported (FR-96). Windows are UTC and lie inside each recording:
// Mission A 7 April 00:00 to 24:00, Mission B 14 April 00:00 to 24:00, its re-export 14 April 06:00 to 15 April
// 06:00, Mission C 21 April 00:00 to 12:00. Each is read at 1 s from the bow sensor, which every import holds.
// The recordings are of a mild April (about 9 to 24 °C), so the frost and snow notes are the crew's, not the logger's.

import type { DoiSeed } from '../client/session';

const BOW = 'urn:x-barge:sensor:bow';
const fav = (label: string, note: string, tags: string[], file: string, start: string, end: string, fields: string[]): DoiSeed =>
  ({ label, note, tags, file, start, end, resolution: 'PT1S', sources: [{ system: BOW, output: 'weather', fields }] });

const A = 'MISSION_A_20310407.csv';
const B = 'MISSION_B_20310414.csv';
const BR = 'MISSION_B_20310414_REEXPORT.csv';
const C = 'MISSION_C_20310421.csv';
const TEMP_RH = ['air_temperature', 'relative_humidity'];
const SKY = ['air_temperature', 'relative_humidity', 'solar_irradiance'];
const WIND = ['air_temperature', 'apparent_wind_speed', 'apparent_wind_direction'];

export const DEMO_FAVOURITES: DoiSeed[] = [
  // Mission A: a dry, sunny day that warms to 24 °C, then a damp night.
  fav('Gas Street Basin', 'Mild night moored in the basin, light breeze and steady pressure.', ['dry'], A, '2031-04-07T00:30:00Z', '2031-04-07T01:30:00Z', TEMP_RH),
  fav('Farmer’s Bridge Locks', 'Coolest spell before dawn, down to 9.5 °C; frost forecast on the higher ground did not reach the cut.', ['cold', 'frost'], A, '2031-04-07T06:15:00Z', '2031-04-07T06:45:00Z', TEMP_RH),
  fav('Brindley Place', 'Sun up over the towpath, irradiance climbing fast under a clear sky.', ['dry', 'warm'], A, '2031-04-07T08:00:00Z', '2031-04-07T09:30:00Z', SKY),
  fav('Tardebigge Locks', 'Warmest of the flight: 24 °C and humidity down near 30 %.', ['warm', 'dry'], A, '2031-04-07T15:00:00Z', '2031-04-07T15:45:00Z', SKY),
  fav('Edstone Aqueduct', 'Cloud bank crossing the aqueduct: sunshine drops away for a quarter of an hour.', ['cloudy'], A, '2031-04-07T16:00:00Z', '2031-04-07T16:15:00Z', SKY),
  fav('Hatton Locks', 'Breezy after dark, dew on the balance beams and humidity climbing past 80 %.', ['damp', 'cold'], A, '2031-04-07T22:15:00Z', '2031-04-07T23:45:00Z', WIND),

  // Mission B: a grey, damp, breezy day.
  fav('Delph Nine Locks', 'Chilly and saturated in the small hours: under 8 °C at times, humidity about 90 %.', ['cold', 'damp'], B, '2031-04-14T03:15:00Z', '2031-04-14T04:00:00Z', TEMP_RH),
  fav('Dudley Tunnel portal', 'Overcast morning, the sun barely through; damp air drifting out of the tunnel.', ['cloudy', 'damp'], B, '2031-04-14T09:00:00Z', '2031-04-14T10:00:00Z', SKY),
  fav('Netherton Tunnel', 'Gusty and grey at the southern portal, wind over 15 kn.', ['cloudy', 'cold'], B, '2031-04-14T08:00:00Z', '2031-04-14T08:30:00Z', WIND),
  fav('Black Country Museum moorings', 'Brightest spell of a dull day, 19 °C in a gap in the cloud.', ['warm'], B, '2031-04-14T14:00:00Z', '2031-04-14T15:00:00Z', SKY),
  fav('Wolverhampton 21 Locks', 'Evening drizzle, humidity back up near 90 % as the light goes.', ['damp', 'cloudy'], B, '2031-04-14T19:30:00Z', '2031-04-14T21:30:00Z', TEMP_RH),

  // Mission B, re-exported: the same day from 06:00, and the cold night after it.
  fav('Autherley Junction', 'Low cloud over the junction, a dark morning with a stiff breeze.', ['cloudy', 'cold'], BR, '2031-04-14T07:30:00Z', '2031-04-14T08:15:00Z', WIND),
  fav('Brewood', 'Mild afternoon for the Shropshire Union, the sun out between showers.', ['warm'], BR, '2031-04-14T13:30:00Z', '2031-04-14T14:30:00Z', SKY),
  fav('Stourbridge Sixteen Locks', 'Raw night, near 10 °C and misty; crews reported frost on the cabin roofs upstream.', ['cold', 'frost', 'damp'], BR, '2031-04-15T02:15:00Z', '2031-04-15T03:00:00Z', TEMP_RH),
  fav('Stourport Basins', 'Fog on the river before dawn, 95 % humidity; a flurry of sleet and snow was reported on the Clent Hills.', ['damp', 'snow', 'cold'], BR, '2031-04-15T04:15:00Z', '2031-04-15T05:00:00Z', TEMP_RH),

  // Mission C: a calm, cool night and a bright, dry morning.
  fav('Hawkesbury Junction', 'Calm and cool at Sutton Stop, wind under 3 kn.', ['cold', 'dry'], C, '2031-04-21T02:30:00Z', '2031-04-21T03:15:00Z', WIND),
  fav('Coventry Canal Basin', 'Coolest of the night, down to 10.3 °C; snow showers in the forecast came to nothing.', ['cold', 'snow'], C, '2031-04-21T04:30:00Z', '2031-04-21T04:45:00Z', TEMP_RH),
  fav('Kingswood Junction', 'Thick cloud at breakfast, sunshine dropping to almost nothing for a while.', ['cloudy'], C, '2031-04-21T07:45:00Z', '2031-04-21T08:30:00Z', SKY),
  fav('Wootton Wawen Aqueduct', 'A passing cloud halves the sunshine over the aqueduct.', ['cloudy'], C, '2031-04-21T09:45:00Z', '2031-04-21T10:15:00Z', SKY),
  fav('Bancroft Basin, Stratford', 'Bright, warm and dry by late morning: 20 °C and humidity in the low 40s.', ['warm', 'dry'], C, '2031-04-21T10:30:00Z', '2031-04-21T11:45:00Z', SKY),
];
