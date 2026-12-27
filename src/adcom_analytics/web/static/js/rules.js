// How events, results and players are classified. rules.py has the same rules for the
// statistics that are calculated in advance.

export const EVENT_TYPES = [
  { from: 200, name: 'Supreme', length: '11 days' },
  { from: 130, name: 'Mini Supreme', length: '7 days' },
  { from: 72, name: 'Weekend', length: '4 days' },
  { from: 44, name: 'Fusion', length: '2 days' },
  { from: 0, name: 'Mini', length: '1 day' },
];

export const typeLabel = (type) => `${type.name} (${type.length})`;

export const typeOfHours = (hours) => EVENT_TYPES.findIndex((type) => hours >= type.from);

export const STATUSES = {
  future: ['Future', 'Has not started.'],
  processing: [
    'Processing',
    'Results are being imported, or shortboards are still being filled in.',
  ],
  current: ['Current', 'Results are saved when the event ends.'],
  complete: ['Complete', 'Every player’s result is saved.'],
  archived: [
    'Complete (archived)',
    'The game had already archived this event, so only some players’ results could be saved.',
  ],
  none: ['No Event', 'Scheduled, but the game never ran a leaderboard for it.'],
  missing: ['Missing', 'The event ended and no results were saved.'],
  error: ['Error', 'The last import stopped with an error.'],
};

const DAY = 24 * 3600 * 1000;

// The part of an event's status that only depends on today's date
export function statusByDate(event, now = Date.now()) {
  if (event.start > now) return 'future';
  if (event.end > now) return 'current';
  return now - event.end < DAY ? 'processing' : 'missing';
}

// --- Brackets ------------------------------------------------------------------------

export const BRACKETS = [
  'Top 100%',
  'Top 75%',
  'Top 50%',
  'Top 25%',
  'Top 10%',
  'Top 5%',
  'Top 1%',
  'Top 100',
  'Top 25',
  'Top 5',
  'Champion',
];

const { floor } = Math;

// 0 to 10: the whole part is the bracket, the decimals how far through it
export function bracketScore(place, players) {
  if (place === 1) return 10;
  const share = place / players;
  let range;
  if (place <= 5) range = [9, 1, 5];
  else if (place <= 25) range = [8, 5, 25];
  else if (place <= 100) range = [7, 25, 100];
  else if (share <= 0.01) range = [6, 100, floor(players / 100)];
  else if (share <= 0.05) range = [5, floor(players / 100), floor(players / 20)];
  else if (share <= 0.1) range = [4, floor(players / 20), floor(players / 10)];
  else if (share <= 0.25) range = [3, floor(players / 10), floor(players / 4)];
  else if (share <= 0.5) range = [2, floor(players / 4), floor(players / 2)];
  else if (share <= 0.75) range = [1, floor(players / 2), floor(players / (4 / 3))];
  else range = [0, floor(players / (4 / 3)), players];
  const [bracket, best, worst] = range;
  return bracket + (worst - place) / (worst - best);
}

const LEVELS = [
  [30, 'God'],
  [26, 'Expert'],
  [20, 'Advanced'],
  [16, 'Intermediate'],
  [0, 'Beginner'],
];

// The top level depends on whether the player was ever in a $100+ spending shortboard
export function playerLevel(bracketScoreSum, spentOver100) {
  const name = LEVELS.find(([from]) => +bracketScoreSum.toFixed(4) >= from)[1];
  return spentOver100 && name === 'God' ? 'Whale' : name;
}

// --- Shortboards ---------------------------------------------------------------------

// Symbol and full name of each group, numbered from 1
export const SHORTBOARD_GROUPS = [
  null,
  ['<<', 'Motherland rank 1–18'],
  ['<', 'Motherland rank 19–29'],
  ['-', '<$2 lifetime spent'],
  ['$', '$2–$99 lifetime spent'],
  ['$$', '$100–$499 lifetime spent'],
  ['$$$', '>$500 lifetime spent'],
  ['globe', 'Spending-agnostic'],
];

export const isOver100Group = (group) => group === 5 || group === 6;

// --- Players' names ------------------------------------------------------------------

const ADJECTIVES =
  'Supreme Super Glorious Marvelous Brilliant Great Prosperous Red Pink Crimson Scarlet Patriotic True Model Communistic Iron'.split(
    ' ',
  );
const NOUNS =
  'Chicken Captain Communist Comrade Leader Guardian Guard Worker Pioneer Soldier Proletariat Revolutionist Socialist'.split(
    ' ',
  );
const NUMERALS = 'I V X L C D M'.split(' ');

// The game makes every name from the player's number, so many players share one
export function playerName(playerNumber) {
  if (!playerNumber) return '(no name)';
  const adjective = ADJECTIVES[playerNumber % 16];
  const noun = NOUNS[(playerNumber * 2 + 7) % 13];
  return `${adjective} ${noun} ${NUMERALS[(playerNumber * 3 + 4) % 7]}`;
}

// --- Results -------------------------------------------------------------------------

// Not the same as the row, because a few old events have missing places
export const trophiesAt = (results, place) =>
  results.find((result) => result.place === place)?.trophies ?? null;

export const isOverMaximum = (trophies, event) =>
  event.maximum != null && trophies > event.maximum;
