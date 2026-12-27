import { playersPerEventChart } from '../charts.js';
import { site } from '../data.js';
import { h } from '../dom.js';
import { figure, moment, number, yearsAndMonths } from '../format.js';
import { eventTable, heading, note, statistics } from '../parts.js';

export const finishedEvents = () =>
  site.events.filter((event) => ['complete', 'archived', 'processing'].includes(event.status))
    .length;

// Players who are only in results that could not be saved. Estimated once, on 2026-12-26: from
// the accounts created during the outage and the usual share of accounts that play an event.
// Hiding stretches of complete events in the same way gave the range
const MISSING_PLAYERS = { estimate: 213_000, low: 185_000, high: 241_000 };

export function homePage() {
  const { events } = site;
  const withStatus = (...statuses) => events.filter((e) => statuses.includes(e.status));
  const past = events.filter((e) => !['future', 'current', 'none'].includes(e.status));
  const recent = [
    ...past.slice(-5),
    ...withStatus('current'),
    ...withStatus('future').slice(0, 5),
  ];
  const first = events.find((event) => event.saved);
  const total = (key) => events.reduce((sum, event) => sum + (event[key] ?? 0), 0);
  const played = total('players');
  const saved = total('saved');
  return [
    h('h1', {}, 'Home'),
    note(
      'This site hosts archived data and analytics for events in the idle game AdVenture Communist (AdCom). Players can see their own standing in most events, leaderboards, and aggregate statistics collected since 2022. An outage in the collector script through 2025 and early-2026 resulted in incomplete data during that time period.',
    ),
    first &&
      statistics(
        [
          ['Events that have finished', number(finishedEvents())],
          ['Since first recorded event', yearsAndMonths(first.start, new Date())],
          ['Saved leaderboard entries', number(saved)],
          ['Unique players in database', number(site.uniquePlayers)],
        ],
        'sum',
        h(
          'div',
          { class: 'up' },
          h('div', {}, 'Last updated ', figure(moment(site.updatedAt))),
          h(
            'div',
            {},
            'Roughly ',
            figure(number(MISSING_PLAYERS.estimate)),
            ' (90% ',
            figure(`${number(MISSING_PLAYERS.low)}–${number(MISSING_PLAYERS.high)}`),
            ') more unique players over ',
            figure(number(played - saved)),
            ' missing records.',
          ),
        ),
      ),
    // Event 7 was only on Android, so its count would look like a drop
    playersPerEventChart(events.filter((event) => event.players && event.number !== 7)),
    heading('Recent Events'),
    eventTable(recent).box,
    h('p', { class: 'all' }, h('a', { href: '/events' }, 'View all events')),
  ];
}
