// Your History, found by PlayFab ID, and the same page for any player, by number.

import { goTo, pathOf } from '../address.js';
import { runningTotalChart } from '../charts.js';
import { findPlayer, loadPlayer, setYourself, site } from '../data.js';
import { h, muted } from '../dom.js';
import { eventFilter } from '../filters.js';
import { eventDays, figure, number, percent } from '../format.js';
import {
  countOverMaximum,
  eventColumns,
  eventIcon,
  globalRankColumn,
  heading,
  info,
  labelledPlayerIcon,
  note,
  overMaximumNote,
  rankColumn,
  shortboardColumn,
  shortboardPlaceColumn,
  timeColumn,
  topColumn,
  trophiesColumn,
} from '../parts.js';
import {
  BRACKETS,
  EVENT_TYPES,
  bracketScore,
  isOver100Group,
  isOverMaximum,
  playerLevel,
  playerName,
  typeLabel,
} from '../rules.js';
import { field, table } from '../table.js';

// --- Pages ---------------------------------------------------------------------------

// showPage puts the content of a page on screen, for players without a link of their own
export async function historyPage(playerNumber, showPage) {
  if (!playerNumber) {
    return [
      h('h1', {}, 'Your History'),
      note('Enter your PlayFab ID to see every event you played.'),
      lookupForm(showPage),
    ];
  }
  const player = await loadPlayer(playerNumber);
  setYourself(player);
  return yourHistory(player, showPage);
}

export async function playerPage(playerNumber) {
  const player = await loadPlayer(playerNumber);
  return [
    h('h1', {}, 'Player History', muted(playerName(player.number))),
    ...history(player),
  ];
}

const yourHistory = (player, showPage) => [
  h('h1', {}, 'Your History', muted(playerName(player.number))),
  lookupForm(showPage),
  ...history(player),
];

// The ID stays in this browser, so that it does not have to be entered again
const SAVED_ID = 'adcom-event-analytics:playfab-id';

function savedId() {
  try {
    return localStorage.getItem(SAVED_ID) ?? '';
  } catch {
    return ''; // The browser does not allow saving
  }
}

function saveId(id) {
  try {
    if (id) localStorage.setItem(SAVED_ID, id);
    else localStorage.removeItem(SAVED_ID);
  } catch {
    // It works without, but has to be entered every time
  }
}

function lookupForm(showPage) {
  const input = h('input', {
    value: savedId(),
    placeholder: 'e.g. 1A2B3C4D5E6F7890',
    size: 24,
    maxlength: 40,
    autocomplete: 'off',
    autocapitalize: 'characters',
    spellcheck: 'false',
    'aria-describedby': 'lookup-error',
    oninput() {
      error.replaceChildren();
      if (!input.value.trim()) saveId('');
    },
  });
  const error = h('span', { id: 'lookup-error', class: 'err', 'aria-live': 'polite' });
  const button = h('button', { class: 'b' }, 'Open');
  return h(
    'form',
    {
      class: 'bar',
      novalidate: true,
      async onsubmit(submit) {
        submit.preventDefault();
        if (!input.value.trim()) {
          error.textContent = 'Enter a PlayFab ID';
          return;
        }
        button.disabled = true;
        try {
          const player = await findPlayer(input.value);
          saveId(input.value.trim().toUpperCase());
          setYourself(player);
          // The address only ever has the player's number, never the ID
          const address = player.link ? `history/${player.link}` : 'history';
          if (player.link && pathOf(location) !== address) goTo(address);
          else showPage(yourHistory(player, showPage));
        } catch (problem) {
          error.textContent = problem.message;
        } finally {
          button.disabled = false;
        }
      },
    },
    field('PlayFab ID', input),
    button,
    error,
  );
}

function history(player) {
  const { results } = player;
  const spentOver100 = results.some((result) => isOver100Group(result.group));
  const names = [...new Set(results.map((result) => result.event.name))];
  const filter = eventFilter(names, () => update());
  const squares = eventSquares(player);
  const totals = [
    runningTotalChart('Cumulative events played', 'events', () => 1),
    runningTotalChart('Cumulative trophies', 'trophies', (result) => result.trophies),
  ];
  const best = bestResults(spentOver100);
  const log = table({
    rows: results,
    sort: 'number',
    direction: -1,
    isRed: (result) => isOverMaximum(result.trophies, result.event),
    columns: [
      {
        key: 'number',
        label: '#',
        numeric: true,
        firstDirection: -1,
        value: (row) => row.event.number,
      },
      {
        key: 'icon',
        label: h('span', { class: 'sr' }, 'Player icon'),
        render: (row) => (row.avatar ? labelledPlayerIcon(row.avatar) : null),
      },
      ...eventColumns((row) => row.event),
      globalRankColumn,
      rankColumn,
      trophiesColumn,
      topColumn((row) => row.players),
      shortboardColumn,
      shortboardPlaceColumn,
      timeColumn((row) => row.event),
    ],
  });

  function update() {
    const shown = results.filter((result) => filter.matches(result.event));
    log.setRows(shown);
    totals.forEach((chart) => chart.setResults(shown));
    squares.setFilter(filter);
    best.setResults(shown, filter.matches);
    filter.showCount(shown.length);
  }

  update();
  return [
    filter.bar,
    squares.box,
    h(
      'div',
      { class: 'g' },
      totals.map((chart) => chart.box),
    ),
    best.box,
    heading('Event Log'),
    overMaximumNote(countOverMaximum(results, (result) => result.event)),
    h('div', { class: 'tight' }, log.box),
  ].filter(Boolean);
}

// --- Best results --------------------------------------------------------------------

const LEVEL_EXPLANATION =
  'Based on the Bracket Score Sum: Beginner is below 16, Intermediate starts at 16, Advanced at 20, Expert at 26, and God at 30. God becomes Whale for players who have been in a shortboard for $100 or more lifetime spent.';

// The best result by a key, with how often it was played
function bestBy(results, key) {
  const best = new Map();
  for (const result of results) {
    const id = key(result);
    const known = best.get(id);
    if (!known || result.score > known.score) {
      best.set(id, { ...result, count: (known?.count ?? 0) + 1 });
    } else known.count++;
  }
  return best;
}

function bestResults(spentOver100) {
  // Events and types that were never played have a row too. In it, everything but the
  // count and the score is a dash
  const forUnplayed = (column) => {
    if (['type', 'count', 'score'].includes(column.key)) return column;
    const { value, render, cells, key } = column;
    return {
      ...column,
      value: value && ((row) => (row.unplayed ? null : value(row))),
      cells: cells && ((row) => (row.unplayed ? ['–', '/', '–'] : cells(row))),
      render(row) {
        if (row.unplayed) {
          return key === 'event' && row.event ? [eventIcon(row.event), row.event.name] : '–';
        }
        if (render) return render(row);
        return column.numeric ? number(value(row)) : (value(row) ?? '–');
      },
    };
  };
  const resultColumns = [
    globalRankColumn,
    topColumn((row) => row.players),
    trophiesColumn,
    { key: 'bracket', label: 'Bracket', render: (row) => BRACKETS[Math.floor(row.score)] },
    {
      key: 'score',
      label: 'Bracket Score',
      numeric: true,
      firstDirection: -1,
      value: (row) => row.score,
      render: (row) => row.score.toFixed(4),
    },
  ];
  const shared = {
    rows: [],
    empty: 'No events to show',
    isRed: (row) => !row.unplayed && isOverMaximum(row.trophies, row.event),
  };
  const byType = table({
    ...shared,
    sort: 'type',
    columns: [
      {
        key: 'type',
        label: 'Event Type',
        value: (row) => row.type,
        render: (row) => typeLabel(EVENT_TYPES[row.type]),
      },
      ...eventColumns((row) => row.event),
      ...resultColumns,
    ].map(forUnplayed),
  });
  const byEvent = table({
    ...shared,
    sort: 'score',
    direction: -1,
    columns: [
      ...eventColumns((row) => row.event),
      {
        key: 'count',
        label: 'Times Played',
        numeric: true,
        firstDirection: -1,
        value: (row) => row.count,
      },
      ...resultColumns,
    ].map(forUnplayed),
  });

  const holder = h('div', {}, byType.box);
  const buttons = [
    ['By event type', byType],
    ['By event', byEvent],
  ].map(([label, shownTable], index) =>
    h(
      'button',
      {
        class: 'b',
        'aria-pressed': String(index === 0),
        onclick() {
          buttons.forEach((button, i) =>
            button.setAttribute('aria-pressed', String(i === index)),
          );
          holder.replaceChildren(shownTable.box);
        },
      },
      label,
    ),
  );
  const summary = h('div', { class: 'rd ex' });
  const include = h('input', { type: 'checkbox', onchange: () => update() });
  const included = h('span', { class: 'err' });
  let results = [];
  let matches = () => true;

  function update() {
    included.textContent = `Events with a known issue affecting the leaderboards are ${
      include.checked ? 'included' : 'excluded'
    }`;
    const counts = (event) => include.checked || !event.notice;
    const scored = results
      .filter((result) => counts(result.event))
      .map((result) => ({
        ...result,
        type: result.event.type,
        score: bracketScore(result.place, result.players),
      }));
    const types = bestBy(scored, (result) => result.type);
    const events = bestBy(scored, (result) => result.event.name);
    for (const event of site.events) {
      if (!event.saved || !matches(event) || !counts(event)) continue;
      const unplayed = { unplayed: true, score: 0, count: 0 };
      if (!types.has(event.type)) types.set(event.type, { ...unplayed, type: event.type });
      // Shows the newest event of that name
      const known = events.get(event.name);
      if (!known || known.unplayed) {
        events.set(event.name, { ...unplayed, event });
      }
    }
    byType.setRows([...types.values()]);
    byEvent.setRows([...events.values()]);

    // Supreme and Mini Supreme count as one type. The sum needs all four
    const scoreOf = (type) => types.get(type)?.score ?? -1;
    const four = [Math.max(scoreOf(0), scoreOf(1)), scoreOf(2), scoreOf(3), scoreOf(4)];
    summary.hidden = four.some((score) => score < 0);
    if (summary.hidden) return;
    const sum = four.reduce((a, b) => a + b, 0);
    summary.replaceChildren(
      h(
        'span',
        {},
        'Bracket Score Sum: ',
        figure(sum.toFixed(4)),
        ' / ',
        figure('40.0000'),
      ),
      h(
        'span',
        { class: 'lv' },
        'Level: ',
        h('b', {}, playerLevel(sum, spentOver100)),
        info(LEVEL_EXPLANATION),
      ),
    );
  }

  return {
    setResults(newResults, newMatches) {
      results = newResults;
      matches = newMatches;
      update();
    },
    box: h(
      'section',
      { class: 'p best' },
      h(
        'div',
        { class: 'ph' },
        h('h2', {}, 'Best results'),
        h('div', { role: 'group', 'aria-label': 'Group best results' }, buttons),
      ),
      holder,
      summary,
      h(
        'div',
        { class: 'rd ex' },
        included,
        h('label', {}, include, 'Include these events'),
      ),
    ),
  };
}

// --- One square per event ------------------------------------------------------------

// Shaded by Bracket Score from 0 to 6. Anything higher looks the same
const shade = (score) =>
  `background:color-mix(in oklab,var(--ac) ${(9 + (91 * Math.min(score, 6)) / 6).toFixed(1)}%,var(--pn))`;

function eventSquares({ results, archivedEventsKnown }) {
  const resultOf = new Map(results.map((result) => [result.event, result]));
  const byNumber = new Map(site.events.map((event) => [event.number, event]));
  let pinned = null;

  const holder = h('div', {
    class: 'ys',
    role: 'img',
    'aria-label':
      'One square for every event, shaded by Bracket Score. The table below lists every event played.',
  });
  const readout = h('div', { class: 'rd', 'aria-live': 'polite' });
  const title = h('span');

  const kind = (event) => {
    if (resultOf.has(event)) return 'qb';
    return event.status === 'archived' && !archivedEventsKnown ? 'qx' : 'qn';
  };

  function show(event) {
    if (!event) {
      readout.textContent = 'Hover or tap a square to see the event';
      return;
    }
    const result = resultOf.get(event);
    const outcome = result
      ? [
          'Bracket Score ',
          figure(bracketScore(result.place, result.players).toFixed(4)),
          ', Top ',
          figure(percent(result.place, result.players)),
          ', ',
          figure(number(result.trophies)),
          ' trophies',
        ]
      : [kind(event) === 'qx' ? 'no record saved' : 'not played'];
    readout.replaceChildren(
      h('a', { href: `event/${event.number}` }, event.name),
      ', ',
      ...eventDays(event),
      ': ',
      ...outcome,
    );
  }

  const eventAt = (pointer) =>
    byNumber.get(+pointer.target.closest('.q')?.dataset.event || null);
  const mark = (event) => {
    holder.querySelector('.on')?.classList.remove('on');
    if (event) holder.querySelector(`[data-event="${event.number}"]`)?.classList.add('on');
  };
  holder.addEventListener('pointerover', (pointer) => {
    if (!pinned && pointer.pointerType === 'mouse') show(eventAt(pointer));
  });
  holder.addEventListener('pointerleave', (pointer) => {
    if (!pinned && pointer.pointerType === 'mouse') show();
  });
  holder.addEventListener('click', (pointer) => {
    const event = eventAt(pointer);
    pinned = event && pinned !== event ? event : null;
    mark(pinned);
    show(pinned);
  });

  const square = (event) => {
    const result = resultOf.get(event);
    return h('span', {
      class: `q ${kind(event)}`,
      'data-event': event.number,
      style: result ? shade(bracketScore(result.place, result.players)) : null,
    });
  };

  const legend = [
    ['qn', 'Not played'],
    !archivedEventsKnown && ['qx', 'No record saved'],
  ].filter(Boolean);

  return {
    setFilter(filter) {
      const text = `${filter.label()} events by Bracket Score`.trim();
      title.textContent = text[0].toUpperCase() + text.slice(1);
      pinned = null;
      show();
      const years = new Map();
      for (const event of site.events) {
        if (!event.saved || !filter.matches(event)) continue;
        const year = event.start.getFullYear();
        if (!years.has(year)) years.set(year, []);
        years.get(year).push(event);
      }
      holder.replaceChildren(
        ...[...years].map(([year, events]) =>
          h(
            'div',
            { class: 'yr' },
            h('span', { class: 'f mu' }, year),
            h('div', {}, events.map(square)),
          ),
        ),
      );
      if (!years.size) holder.replaceChildren(h('p', { class: 'mu' }, 'No events to show'));
    },
    box: h(
      'section',
      { class: 'p', style: 'margin:0 0 12px' },
      h(
        'h2',
        {},
        title,
        info(
          'Bracket Score is a decimal score in the range 0–10 for each event based on where you placed; each integer represents a bracket threshold, like Top 50% or Top 100, and higher is better.',
        ),
      ),
      h(
        'div',
        { class: 'key' },
        h('span', {}, figure('0'), h('i', { class: 'ramp bs' }), figure('6'), ' or higher'),
        legend.map(([className, label]) =>
          h('span', {}, h('i', { class: `q ${className}` }), label),
        ),
      ),
      holder,
      readout,
    ),
  };
}
