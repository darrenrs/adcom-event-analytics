// Totals across events. Only ones that the missing archived results cannot change much.

import { barChart } from '../charts.js';
import { loadAggregate, site } from '../data.js';
import { h } from '../dom.js';
import { figure, number } from '../format.js';
import { heading, note, playerLink, statistics } from '../parts.js';
import { playerName } from '../rules.js';
import { table } from '../table.js';
import { finishedEvents } from './home.js';

const FIRST_QUARTER_AFTER_GAP = '2026 Q1';

function topTable(rows, label, valueOf) {
  return table({
    rows,
    columns: [
      { key: 'rank', label: '#', numeric: true, render: (row) => row.rank },
      {
        key: 'name',
        label: 'Name',
        render: (row) => playerLink(row.link && row.number, playerName(row.number)),
      },
      { key: 'value', label, numeric: true, render: valueOf },
      {
        key: 'events',
        label: 'Events Played',
        numeric: true,
        render: (row) => `${number(row.events)} / ${number(finishedEvents())}`,
      },
    ],
  }).box;
}

function retentionTable({ quarters, rows }) {
  const gapBefore = quarters.indexOf(FIRST_QUARTER_AFTER_GAP);
  const quarterHeading = (name) => h('th', {}, name.slice(0, 4), h('br'), name.slice(5));
  const cell = (share) => {
    if (share == null) return h('td');
    // Shares above 60% are rare, so the shading ends there
    const shade = (45 * Math.sqrt(Math.min(share, 60) / 60)).toFixed(1);
    return h(
      'td',
      {
        class: 'n',
        style: `background:color-mix(in oklab,var(--ac) ${shade}%,var(--pn))`,
      },
      `${share.toFixed(1)}%`,
    );
  };
  return h(
    'div',
    { class: 't co', tabindex: 0 },
    h(
      'table',
      {},
      h(
        'thead',
        {},
        h(
          'tr',
          {},
          h('th', {}, 'Account Created'),
          h('th', {}, 'Accounts'),
          quarters.map((name, i) => [
            i === gapBefore ? h('th', { class: 'gap' }, '2025 Q1 to Q4') : null,
            quarterHeading(name),
          ]),
        ),
      ),
      h(
        'tbody',
        {},
        rows.map((row, r) =>
          h(
            'tr',
            {},
            h('th', { scope: 'row' }, r ? row.quarter : `${row.quarter} or before`),
            h('td', { class: 'n' }, number(row.accounts)),
            row.shares.map((share, i) => [
              i === gapBefore && r === 0
                ? h('td', { class: 'gap', rowspan: rows.length }, 'Results are not complete')
                : null,
              cell(share),
            ]),
          ),
        ),
      ),
    ),
  );
}

const EVENTS_IN_BAR = 5;

function eventsPlayedChart({ events, players }) {
  const bins = Array.from({ length: Math.ceil(events / EVENTS_IN_BAR) }, (_, i) => {
    const before = i * EVENTS_IN_BAR;
    const to = Math.min(events, before + EVENTS_IN_BAR);
    return {
      count: players.slice(before, to).reduce((a, b) => a + b, 0),
      tick: before % 50 === 0 ? number(before) : '',
      tickAtEdge: true,
      label: () => [
        figure(to === before + 1 ? number(to) : `${number(before + 1)}–${number(to)}`),
        ' events',
      ],
    };
  });
  const total = players.reduce((a, b) => a + b, 0);
  return barChart('Events played', bins, `${number(total)} players.`);
}

export async function aggregatePage() {
  const data = await loadAggregate();
  const bracketRows = data.topBracketScores.map((row) => ({
    ...row,
    // Players with the same score share a rank
    rank: 1 + data.topBracketScores.filter((r) => r.sum.toFixed(4) > row.sum.toFixed(4)).length,
  }));
  const topPanel = (title, content) =>
    h('section', { class: 'p bk' }, h('h2', {}, title), content);
  return [
    h('h1', {}, 'Aggregate Statistics'),
    h(
      'div',
      { class: 'g' },
      topPanel(
        'Top 10 by Lifetime Trophies',
        topTable(
          data.topTrophies.map((row, i) => ({ ...row, rank: i + 1 })),
          'Lifetime Trophies',
          (row) => number(row.trophies),
        ),
      ),
      topPanel(
        'Top 10 by Bracket Score Sum',
        topTable(bracketRows, 'Bracket Score Sum', (row) => row.sum.toFixed(4)),
      ),
    ),
    note(
      'Bracket Score Sum adds a player’s best Bracket Score from each of four event types, up to ',
      figure('10'),
      ' each. Supreme and Mini Supreme count as one type. Events with a known issue affecting the leaderboards are excluded.',
    ),
    note(
      'Both lists leave out players who have ever scored more trophies than is realistically possible in an event. That limit is shown as “Maximum trophies” on each event’s page. Events with a known issue, marked with a red asterisk, are not checked.',
    ),
    heading('Perfect Attendance'),
    statistics([
      [
        'Players who have never missed an event',
        [
          number(data.neverMissed),
          ' ',
          h(
            'span',
            { class: 'mu of' },
            `${((data.neverMissed / data.accounts) * 100).toFixed(5)}%`,
            h('span', {}, ' of the game’s entire playerbase'),
          ),
        ],
      ],
    ]),
    note('Since the full rollout of the modern leaderboards on August 30, 2022.'),
    heading('Events Played'),
    note(
      'How many of the ',
      figure(number(data.eventsPlayed.events)),
      ' events with complete results each player has played, for everyone with at least one. Another ',
      figure(number(site.events.filter((event) => event.status === 'archived').length)),
      ' events, mostly from 2025 and early 2026, are missing players and are not counted, so the real numbers are higher for anyone who played in them.',
    ),
    eventsPlayedChart(data.eventsPlayed),
    heading('Player Retention'),
    note(
      'Accounts created in each quarter, and the share of them who played at least one event in that quarter and each later one. Most accounts never play an event. The first row includes everyone who was already playing, and 2026 Q1 only counts events from February on.',
    ),
    retentionTable(data.retention),
  ];
}
