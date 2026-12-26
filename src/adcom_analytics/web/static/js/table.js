// Tables that can be sorted by their headings and split into pages.

import { h } from './dom.js';
import { figure, number } from './format.js';

// Columns: {key, label, value, render, numeric, firstDirection, wide, cells, cellClasses, span}
//   value(row)  what to sort by. Without it, the heading does not sort
//   render(row) what to show, if it is not the value
//   cells(row)  several cells under one heading, with cellClasses. span: the heading's width
export function table({
  columns,
  rows,
  sort,
  direction = 1,
  pageSize = 0,
  empty = '0 rows',
  isRed,
}) {
  let sortKey = sort;
  let sortDirection = direction;
  let page = 0;
  let marked = null;
  columns = columns.filter(Boolean);

  const scroller = h('div', { class: 't', tabindex: '0' });
  const pager = h('div', { class: 'bar', style: 'margin:8px 0 0' });
  const box = h('div', {}, scroller, pager);

  function sorted() {
    const column = columns.find((c) => c.key === sortKey);
    if (!column) return rows;
    return [...rows].sort((a, b) => {
      const x = column.value(a);
      const y = column.value(b);
      // Rows without a value come last in both directions
      if (x == null || y == null) return (x == null) - (y == null);
      if (x === y) return 0;
      return x < y ? -sortDirection : sortDirection;
    });
  }

  function heading(column) {
    const isSorted = column.key === sortKey;
    const arrow = isSorted ? (sortDirection > 0 ? ' ▲' : ' ▼') : '';
    const sortByThis = () => {
      if (isSorted) sortDirection = -sortDirection;
      else {
        sortKey = column.key;
        sortDirection = column.firstDirection ?? 1;
      }
      page = 0;
      draw();
      scroller.querySelectorAll('th')[columns.indexOf(column)].firstChild.focus();
    };
    return h(
      'th',
      {
        class: column.cells ? 'gr' : column.wide ? 'w' : column.numeric && 'n',
        colspan: column.span,
        'aria-sort': isSorted ? (sortDirection > 0 ? 'ascending' : 'descending') : null,
      },
      column.value
        ? h('button', { onclick: sortByThis }, [column.label].flat(), arrow)
        : column.label,
    );
  }

  function cells(column, row) {
    if (column.cells) {
      return column
        .cells(row)
        .map((content, i) => h('td', { class: column.cellClasses[i] }, content));
    }
    let content;
    if (column.render) content = column.render(row);
    else content = column.numeric ? number(column.value(row)) : (column.value(row) ?? '–');
    return h('td', { class: column.wide ? 'w' : column.numeric && 'n' }, content);
  }

  function line(row) {
    const classes = [isRed?.(row) && 'ov', row === marked && 'me'].filter(Boolean);
    return h(
      'tr',
      { class: classes.join(' ') || null },
      columns.map((column) => cells(column, row)),
    );
  }

  function draw() {
    const all = sorted();
    const pages = pageSize ? Math.max(1, Math.ceil(all.length / pageSize)) : 1;
    page = Math.min(page, pages - 1);
    const first = page * pageSize;
    const shown = pageSize ? all.slice(first, first + pageSize) : all;
    const noRows = h('tr', {}, h('td', { colspan: columns.length + 2, class: 'mu' }, empty));
    scroller.replaceChildren(
      h(
        'table',
        {},
        h('thead', {}, h('tr', {}, columns.map(heading))),
        h('tbody', {}, shown.length ? shown.map(line) : noRows),
      ),
    );
    if (pages === 1) {
      pager.replaceChildren();
      return;
    }
    const turn = (by) => () => {
      page = Math.min(pages - 1, Math.max(0, page + by));
      draw();
    };
    pager.replaceChildren(
      h('button', { class: 'b', onclick: turn(-1) }, 'Previous'),
      h('button', { class: 'b', onclick: turn(1) }, 'Next'),
      h(
        'span',
        { class: 'mu', style: 'align-self:center' },
        `rows ${number(first + 1)}–${number(Math.min(all.length, first + pageSize))}`,
        ` of ${number(all.length)}`,
      ),
    );
  }

  draw();
  return {
    box,
    setRows(newRows) {
      rows = newRows;
      page = 0;
      marked = null;
      draw();
    },
    // Marks one row and turns to its page, in the order the table started with
    jumpTo(row) {
      marked = row;
      sortKey = sort;
      sortDirection = direction;
      page = Math.floor(sorted().indexOf(row) / pageSize);
      draw();
      scroller.querySelector('tr.me').scrollIntoView({ block: 'center' });
    },
  };
}

export const field = (label, input) => {
  input.setAttribute('aria-label', label);
  return h('label', {}, label, input);
};

export function select(options, onchange) {
  return h(
    'select',
    { onchange },
    options.map(([value, label]) => h('option', { value }, label)),
  );
}

export const countOf = (count, one, many = `${one}s`) => [
  figure(number(count)),
  ` ${count === 1 ? one : many}`,
];
