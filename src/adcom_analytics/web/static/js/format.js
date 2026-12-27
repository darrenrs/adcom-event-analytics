// Numbers, dates and durations as the site writes them.

import { h } from './dom.js';

export const number = (value) => (value == null ? '–' : value.toLocaleString('en-US'));

// Numbers inside a sentence, in the same font as in tables
export const figure = (text) => h('span', { class: 'f' }, text);

export const unit = (text) => h('span', { class: 'wd' }, text);

export function percent(part, whole) {
  const text = ((part / whole) * 100).toFixed(2);
  return part > 0 && text === '0.00' ? '<0.01%' : `${text}%`;
}

export const players = (count) => [figure(number(count)), count === 1 ? ' player' : ' players'];

// 1st, 2nd, 3rd, 4th, with the letters raised
export function ordinal(value) {
  const isTeen = value % 100 > 10 && value % 100 < 14;
  const letters = isTeen ? 'th' : (['th', 'st', 'nd', 'rd'][value % 10] ?? 'th');
  return [number(value), h('sup', {}, letters)];
}

const two = (value) => String(value).padStart(2, '0');

export const day = (date) =>
  `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`;

const time = (date) =>
  `${two(date.getHours())}:${two(date.getMinutes())}:${two(date.getSeconds())}`;

const timeZone = (date) =>
  new Intl.DateTimeFormat('en-US', { timeZoneName: 'short' })
    .formatToParts(date)
    .find((part) => part.type === 'timeZoneName').value;

export const moment = (date) => `${day(date)} ${time(date)} ${timeZone(date)}`;

export const eventDays = (event) => [figure(day(event.start)), ' to ', figure(day(event.end))];

export const eventTimes = (event) => [
  figure(`${day(event.start)} ${time(event.start)}`),
  ' to ',
  figure(moment(event.end)),
];

// Whole years and months between two dates
export function yearsAndMonths(from, to) {
  let months = (to.getFullYear() - from.getFullYear()) * 12 + to.getMonth() - from.getMonth();
  if (to.getDate() < from.getDate()) months--;
  return [
    [Math.floor(months / 12), 'year'],
    [months % 12, 'month'],
  ].flatMap(([count, word], index) => [
    index ? unit(' ') : null,
    number(count),
    unit(` ${word}${count === 1 ? '' : 's'}`),
  ]);
}

// 4d 03h 12m 09s, starting at the largest unit that is not zero
export function duration(seconds) {
  if (seconds == null) return '–';
  const parts = [
    [Math.floor(seconds / 86400), 'd'],
    [Math.floor(seconds / 3600) % 24, 'h'],
    [Math.floor(seconds / 60) % 60, 'm'],
    [Math.floor(seconds) % 60, 's'],
  ];
  const first = parts.findIndex(([value]) => value > 0);
  return h(
    'span',
    {},
    parts.slice(first < 0 ? 3 : first).map(([value, letter], index) => [
      index ? ' ' : null,
      index ? two(value) : String(value),
      h('span', { class: 'su' }, letter),
    ]),
  );
}
