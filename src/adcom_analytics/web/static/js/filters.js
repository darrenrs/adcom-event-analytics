// The event, type and date filters above All Events and a player's history.

import { h } from './dom.js';
import { day, figure, number } from './format.js';
import { EVENT_TYPES, typeLabel } from './rules.js';
import { field, select } from './table.js';

// extra: more filters as [label, input]. onchange runs after every change
export function eventFilter(names, onchange, extra = []) {
  const byName = select([['', 'All'], ...names.sort().map((name) => [name, name])], () => {
    if (byName.value) byType.value = '';
    onchange();
  });
  const byType = select(
    [['', 'All'], ...EVENT_TYPES.map((type, index) => [index, typeLabel(type)])],
    () => {
      if (byType.value) byName.value = '';
      onchange();
    },
  );
  const from = h('input', { type: 'date', oninput: () => onchange() });
  const to = h('input', { type: 'date', oninput: () => onchange() });
  const counter = h('span', { class: 'mu', 'aria-live': 'polite' });
  const clear = () => {
    for (const input of [byName, byType, from, to, ...extra.map(([, input]) => input)]) {
      input.value = '';
    }
    onchange();
  };
  return {
    bar: h(
      'div',
      { class: 'bar' },
      field('Event', byName),
      field('Event Type', byType),
      extra.map(([label, input]) => field(label, input)),
      field('From', from),
      field('To', to),
      h('button', { class: 'b', onclick: clear }, 'Clear'),
      counter,
    ),
    matches: (event) =>
      (!byName.value || event.name === byName.value) &&
      (!byType.value || event.type === +byType.value) &&
      (!from.value || day(event.end) >= from.value) &&
      (!to.value || day(event.start) <= to.value),
    // What is shown, for a title such as "Weekend events by Bracket Score"
    label() {
      if (byName.value) return byName.value;
      if (byType.value) return EVENT_TYPES[byType.value].name;
      return from.value || to.value ? '' : 'All';
    },
    showCount(count) {
      counter.replaceChildren(figure(number(count)), count === 1 ? ' event' : ' events');
    },
  };
}
