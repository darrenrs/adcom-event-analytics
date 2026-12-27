// Pieces that several pages share: icons, statuses, statistics and table columns.

import { site } from './data.js';
import { h, muted, srOnly } from './dom.js';
import { duration, eventDays, figure, number, percent, unit } from './format.js';
import { SHORTBOARD_GROUPS, STATUSES, isOverMaximum } from './rules.js';
import { table } from './table.js';

// --- Icons ---------------------------------------------------------------------------

export function eventIcon(event, size = 22) {
  const { eventPicture, eventCount } = site.icons;
  const style =
    eventPicture && event.icon != null
      ? `background:url(/data/${eventPicture}) -${event.icon * size}px 0/${eventCount * size}px ${size}px`
      : null;
  return h('span', { class: 'ei', 'aria-hidden': 'true', style });
}

export const playerIconName = (avatar) =>
  avatar ? (site.icons.players.get(avatar)?.name ?? 'Unknown') : '–';

export function playerIcon(avatar) {
  const { playerPicture, playerColumns, players } = site.icons;
  const index = players.get(avatar)?.index;
  let style = null;
  if (playerPicture && index != null) {
    const x = (index % playerColumns) * 22;
    const y = Math.floor(index / playerColumns) * 22;
    style = `background:url(/data/${playerPicture}) -${x}px -${y}px/${playerColumns * 22}px auto`;
  }
  return h('span', { class: 'av', 'aria-hidden': 'true', style });
}

// For tables that show the icon without its name
export const labelledPlayerIcon = (avatar) =>
  h('span', { role: 'img', 'aria-label': playerIconName(avatar) }, playerIcon(avatar));

const GLOBE =
  '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" ' +
  'stroke-width="1.3"><circle cx="8" cy="8" r="6.3"/><ellipse cx="8" cy="8" rx="2.8" ry="6.3"/>' +
  '<path d="M1.7 8h12.6M2.6 4.7h10.8M2.6 11.3h10.8"/></svg>';

export function groupSymbol(group) {
  const [symbol] = SHORTBOARD_GROUPS[group];
  const element = h('span', { 'aria-hidden': 'true' });
  if (symbol === 'globe') element.innerHTML = GLOBE;
  else element.textContent = symbol;
  return element;
}

export function groupWithTip(group) {
  if (!group) return '–';
  const name = SHORTBOARD_GROUPS[group][1];
  return h('span', { class: 'tp', 'data-tip': name }, groupSymbol(group), srOnly(name));
}

// --- Text ----------------------------------------------------------------------------

export const heading = (text, attributes = {}) =>
  h('h1', { style: 'margin-top:24px', ...attributes }, text);

export const note = (...content) => h('p', { class: 'note' }, content);

export const panel = (title, ...content) =>
  h('section', { class: 'p' }, h('h2', {}, title), content);

// A small (i) that explains the label before it
export const info = (text) =>
  h(
    'button',
    { type: 'button', class: 'inf', 'data-tip': text, 'aria-label': 'More information' },
    'i',
  );

// The red asterisk on events with a known issue
export const asterisk = (event) =>
  event.notice
    ? h(
        'span',
        { class: 'ast', 'data-tip': event.notice, tabindex: 0 },
        '*',
        srOnly(' known problem'),
      )
    : null;

export const statusText = (event) =>
  h(
    'span',
    {
      class: event.status + (event.notice ? ' sq' : ''),
      'data-tip': event.notice,
      tabindex: event.notice ? 0 : null,
    },
    STATUSES[event.status][0],
  );

export const statistics = (items, className, ...more) =>
  h(
    'dl',
    { class: className },
    items
      .filter(Boolean)
      .map(([label, value]) => h('div', {}, h('dt', {}, label), h('dd', {}, value))),
    more,
  );

export const overMaximumNote = (count) =>
  count
    ? h(
        'p',
        { class: 'note', style: 'margin:0 0 12px' },
        h('span', { class: 'rk' }, 'Red'),
        `: above the maximum trophies for the event (${number(count)} ${
          count === 1 ? 'result' : 'results'
        })`,
      )
    : null;

export const countOverMaximum = (results, eventOf) =>
  results.filter((result) => isOverMaximum(result.trophies, eventOf(result))).length;

export const playerLink = (playerNumber, name) =>
  playerNumber ? h('a', { href: `/player/${playerNumber}` }, name) : name;

// --- Table columns -------------------------------------------------------------------

const bar = (share, content, className = 'tb') =>
  h('span', { class: className, style: `--p:${share}%` }, content);

export const eventColumns = (eventOf) => [
  {
    key: 'event',
    label: 'Event',
    render: (row) => {
      const event = eventOf(row);
      return [
        eventIcon(event),
        h('a', { href: `/event/${event.number}` }, event.name),
        asterisk(event),
      ];
    },
  },
  {
    key: 'date',
    label: 'Date',
    firstDirection: -1,
    value: (row) => +eventOf(row).start,
    render: (row) => eventDays(eventOf(row)),
  },
];

export const rankColumn = {
  key: 'rank',
  label: 'Rank',
  numeric: true,
  firstDirection: -1,
  value: (row) => row.rank,
};

export const trophiesColumn = {
  key: 'trophies',
  label: 'Trophies',
  numeric: true,
  firstDirection: -1,
  value: (row) => row.trophies,
};

export const topColumn = (playersOf) => ({
  key: 'top',
  label: 'Top %',
  numeric: true,
  value: (row) => row.place / playersOf(row),
  render: (row) => {
    const players = playersOf(row);
    return bar(
      (100 * (1 - row.place / players)).toFixed(2),
      percent(row.place, players),
      'tb pb',
    );
  },
});

export const shortboardColumn = {
  key: 'shortboard',
  label: 'Shortboard',
  span: 2,
  cellClasses: ['sy', 'n'],
  cells: (row) => [groupWithTip(row.group), row.group ? number(row.shortboard) : '–'],
};

export const shortboardPlaceColumn = {
  key: 'shortboardPlace',
  label: 'Shortboard Place',
  numeric: true,
  value: (row) => row.shortboardPlace,
  render: (row) =>
    row.shortboardPlace ? `${row.shortboardPlace} / ${row.shortboardSize}` : '–',
};

export const timeColumn = (eventOf) => ({
  key: 'time',
  label: 'Time Elapsed',
  numeric: true,
  firstDirection: -1,
  value: (row) => row.seconds,
  render: (row) =>
    row.seconds == null
      ? '–'
      : bar(
          Math.min(100, row.seconds / eventOf(row).hours / 36).toFixed(1),
          duration(row.seconds),
        ),
});

export const globalRankColumn = {
  key: 'place',
  label: 'Global Rank',
  span: 3,
  cellClasses: ['n g1', 'n g2', 'n g3'],
  value: (row) => row.place,
  cells: (row) => [number(row.place), '/', number(row.players)],
};

export const eventTable = (rows = []) =>
  table({
    rows,
    sort: 'number',
    direction: -1,
    columns: [
      {
        key: 'number',
        label: '#',
        numeric: true,
        firstDirection: -1,
        value: (event) => event.number,
      },
      ...eventColumns((event) => event),
      {
        key: 'hours',
        label: 'Duration',
        numeric: true,
        firstDirection: -1,
        value: (event) => event.hours,
        render: (event) => [number(event.hours), unit(' hours')],
      },
      {
        key: 'status',
        label: 'Status',
        value: (event) => STATUSES[event.status][0],
        render: statusText,
      },
      {
        key: 'players',
        label: 'Player Count',
        numeric: true,
        firstDirection: -1,
        value: (event) => event.players,
      },
    ],
  });

export { figure, muted };
