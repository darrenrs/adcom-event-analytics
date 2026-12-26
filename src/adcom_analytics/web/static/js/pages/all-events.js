import { site } from '../data.js';
import { h } from '../dom.js';
import { eventFilter } from '../filters.js';
import { eventTable } from '../parts.js';
import { select } from '../table.js';

export function allEventsPage() {
  const status = select(
    [
      ['', 'All past and current'],
      ['future', 'Future'],
      ['all', 'All'],
    ],
    () => update(),
  );
  const events = eventTable();
  const names = [...new Set(site.events.map((event) => event.name))];
  const filter = eventFilter(names, () => update(), [['Status', status]]);

  function hasStatus(event) {
    if (status.value === 'all') return true;
    if (status.value === 'future') return event.status === 'future';
    return event.status !== 'future' && event.status !== 'none';
  }

  function update() {
    const shown = site.events.filter((event) => filter.matches(event) && hasStatus(event));
    events.setRows(shown);
    filter.showCount(shown.length);
  }

  update();
  return [h('h1', {}, 'All Events'), filter.bar, events.box];
}
