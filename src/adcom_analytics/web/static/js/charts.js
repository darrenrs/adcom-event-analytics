// The charts: players per event, bars, running totals, and the join time grid.

import { h, onWidthChange, reserveHeight, svg } from './dom.js';
import { day, eventDays, figure, number, players } from './format.js';
import { EVENT_TYPES, typeLabel } from './rules.js';

const DAY = 24 * 3600 * 1000;

const readoutLine = () => h('div', { class: 'rd', 'aria-live': 'polite' });

// Where the pointer is, in the units of the chart's viewBox
function pointerPosition(chart, pointer, width) {
  const box = chart.getBoundingClientRect();
  const scale = width / box.width;
  return { x: (pointer.clientX - box.left) * scale, y: (pointer.clientY - box.top) * scale };
}

const yearAndMonth = (date) => day(date).slice(0, 7);

// --- Players per event ---------------------------------------------------------------

export function playersPerEventChart(events) {
  const HEIGHT = 250;
  const LEFT = 44;
  const RIGHT = 12;
  const TOP = 10;
  const BOTTOM = 22;
  const hidden = new Set();
  let points = [];
  let pinned = null;
  let dot = null;

  const holder = h('div', { style: 'padding:4px 8px 0' });
  const readout = readoutLine();
  const buttons = EVENT_TYPES.map((type, index) =>
    h(
      'button',
      {
        class: 'b',
        'aria-pressed': 'true',
        onclick() {
          if (hidden.has(index)) hidden.delete(index);
          else hidden.add(index);
          this.setAttribute('aria-pressed', String(!hidden.has(index)));
          draw();
        },
      },
      h('i', { style: `background:var(--s${index})` }),
      typeLabel(type),
    ),
  );

  function show(point) {
    if (!point) {
      dot?.setAttribute('visibility', 'hidden');
      readout.textContent = 'Hover or tap the chart to see an event';
      return;
    }
    const { event } = point;
    dot.setAttribute('cx', point.x);
    dot.setAttribute('cy', point.y);
    dot.setAttribute('fill', `var(--s${event.type})`);
    dot.setAttribute('visibility', 'visible');
    readout.replaceChildren(
      h('a', { href: `#event/${event.number}` }, event.name),
      ', ',
      ...eventDays(event),
      ': ',
      ...players(event.players),
    );
  }

  function draw() {
    const width = Math.max(300, (holder.clientWidth || 1100) - 16);
    const shown = events.filter((event) => event.players && !hidden.has(event.type));
    pinned = null;
    points = [];
    if (!shown.length) {
      holder.replaceChildren(
        h('p', { class: 'mu', style: 'padding:8px' }, 'No player counts to show'),
      );
      readout.textContent = '';
      return;
    }
    let first = Math.min(...shown.map((event) => +event.start));
    let last = Math.max(...shown.map((event) => +event.start));
    if (last - first < DAY * 30) {
      first -= DAY * 15;
      last += DAY * 15;
    }
    const highest = Math.max(...shown.map((event) => event.players));
    const step = [5e3, 1e4, 2e4, 5e4].find((size) => highest / size <= 5) || 5e4;
    const top = Math.ceil(highest / step) * step;
    const x = (time) => LEFT + ((width - LEFT - RIGHT) * (time - first)) / (last - first);
    const y = (value) => TOP + (HEIGHT - TOP - BOTTOM) * (1 - value / top);

    const chart = svg('svg', {
      viewBox: `0 0 ${width} ${HEIGHT}`,
      role: 'img',
      'aria-label':
        'Players per event over time, one line for each event type. The All Events page lists the same numbers.',
    });
    for (let value = 0; value <= top; value += step) {
      chart.append(
        svg('line', {
          x1: LEFT,
          x2: width - RIGHT,
          y1: y(value),
          y2: y(value),
          stroke: 'var(--ln)',
        }),
        svg(
          'text',
          { x: LEFT - 6, y: y(value) + 4, 'text-anchor': 'end' },
          value ? `${value / 1000}K` : '0',
        ),
      );
    }

    const days = (last - first) / DAY;
    const months = days > 800 ? 12 : days > 300 ? 3 : 1;
    let lastLabel = -99;
    for (let month = 0; ; month += months) {
      const date = new Date(new Date(first).getFullYear(), month, 1);
      if (+date > last) break;
      const at = x(+date);
      if (+date < first || at - lastLabel < 52 || at > width - 34) continue;
      lastLabel = at;
      chart.append(
        svg('line', {
          x1: at,
          x2: at,
          y1: HEIGHT - BOTTOM,
          y2: HEIGHT - BOTTOM + 4,
          stroke: 'var(--mu)',
        }),
        svg(
          'text',
          { x: at, y: HEIGHT - 5, 'text-anchor': 'middle' },
          months === 12 ? date.getFullYear() : yearAndMonth(date),
        ),
      );
    }

    EVENT_TYPES.forEach((_, type) => {
      const line = shown
        .filter((event) => event.type === type)
        .sort((a, b) => a.start - b.start)
        .map((event) => ({ x: x(+event.start), y: y(event.players), event }));
      points.push(...line);
      const color = `var(--s${type})`;
      if (line.length > 1) {
        chart.append(
          svg('polyline', {
            points: line.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' '),
            fill: 'none',
            stroke: color,
            'stroke-width': 2,
            'stroke-linejoin': 'round',
          }),
        );
      } else if (line.length) {
        chart.append(svg('circle', { cx: line[0].x, cy: line[0].y, r: 4, fill: color }));
      }
    });

    dot = svg('circle', {
      r: 5,
      stroke: 'var(--pn)',
      'stroke-width': 2,
      visibility: 'hidden',
    });
    chart.append(dot);

    const nearest = (pointer) => {
      const at = pointerPosition(chart, pointer, width);
      const distance = (p) => (p.x - at.x) ** 2 + (p.y - at.y) ** 2;
      return points.reduce((best, p) => (distance(p) < distance(best) ? p : best));
    };
    chart.addEventListener('pointermove', (pointer) => {
      if (!pinned && pointer.pointerType === 'mouse') show(nearest(pointer));
    });
    chart.addEventListener('pointerleave', (pointer) => {
      if (!pinned && pointer.pointerType === 'mouse') show();
    });
    // A click keeps the event, so that its link can be reached
    chart.addEventListener('click', (pointer) => {
      const point = nearest(pointer);
      pinned = pinned === point ? null : point;
      show(point);
    });
    holder.replaceChildren(chart);
    show();
  }

  onWidthChange(holder, draw);
  return h(
    'section',
    { class: 'p', style: 'margin:0 0 16px' },
    h('h2', {}, 'Players per event by event type'),
    h('div', { class: 'lg', role: 'group', 'aria-label': 'Event types shown' }, buttons),
    holder,
    readout,
  );
}

// --- Bars ----------------------------------------------------------------------------

// Bars for the share of players in each range (PMF), or in it and all lower ones (CDF).
// bins: {count, label: () => content, tick, tickAtEdge, from, to}
//   from and to: where the bar starts and ends, from 0 to 1. Without them, all are equal
export function barChart(title, bins, description, below = 'at or below') {
  const LEFT = 44;
  const RIGHT = 8;
  const TOP = 10;
  const BOTTOM = 24;
  const MODES = ['pmf', 'cdf'];
  let mode = 'pmf';
  let selected = null;
  let highlight = () => {};
  let holderWidth = 0;
  let holderHeight = 0;

  const holder = h('div', { class: 'fill' });
  const readout = readoutLine();
  const buttons = MODES.map((name) =>
    h(
      'button',
      {
        class: 'b',
        'aria-pressed': String(name === mode),
        onclick() {
          mode = name;
          selected = null;
          buttons.forEach((button, i) =>
            button.setAttribute('aria-pressed', String(MODES[i] === mode)),
          );
          draw();
        },
      },
      name.toUpperCase(),
    ),
  );

  const total = bins.reduce((sum, bin) => sum + bin.count, 0);
  let running = 0;
  const cumulative = bins.map((bin) => ((running += bin.count) / total) * 100);
  const shares = bins.map((bin) => (bin.count / total) * 100);

  const text = (index, forMode) => [
    ...bins[index].label(),
    ': ',
    ...(forMode === 'pmf'
      ? [...players(bins[index].count), ' (', figure(`${shares[index].toFixed(2)}%`), ')']
      : [figure(`${cumulative[index].toFixed(2)}%`), ` of players ${below}`]),
  ];

  function draw() {
    const width = holder.clientWidth - 8;
    const height = holder.clientHeight - 8;
    if (width < 50 || height < 50) return;
    const inner = width - LEFT - RIGHT;
    const left = (bin, index) => LEFT + inner * (bin.from ?? index / bins.length);
    const barWidth = (bin) =>
      bin.from == null ? inner / bins.length : inner * (bin.to - bin.from);
    const values = mode === 'pmf' ? shares : cumulative;
    const top = mode === 'cdf' ? 100 : Math.ceil(Math.max(...values) / 2) * 2;
    const y = (value) => TOP + (height - TOP - BOTTOM) * (1 - value / top);

    const what =
      mode === 'pmf'
        ? 'share of players in each range'
        : 'share of players at or below each value';
    const chart = svg('svg', {
      viewBox: `0 0 ${width} ${height}`,
      role: 'img',
      'aria-label': `${title}, ${what}. ${description}`,
    });
    for (let i = 0; i <= 4; i++) {
      const value = (top * i) / 4;
      chart.append(
        svg('line', {
          x1: LEFT,
          x2: width - RIGHT,
          y1: y(value),
          y2: y(value),
          stroke: 'var(--ln)',
        }),
        svg(
          'text',
          { x: LEFT - 6, y: y(value) + 4, 'text-anchor': 'end' },
          `${+value.toFixed(1)}%`,
        ),
      );
    }

    const marks = bins.map((bin, index) =>
      svg('rect', {
        class: 'm',
        x: left(bin, index) + 1,
        width: Math.max(1, barWidth(bin) - 2),
        y: y(values[index]),
        height: Math.max(0, height - BOTTOM - y(values[index])),
        fill: 'var(--ac)',
      }),
    );
    chart.append(...marks);
    bins.forEach((bin, index) => {
      if (!bin.tick) return;
      const at = left(bin, index) + (bin.tickAtEdge ? 0 : barWidth(bin) / 2);
      chart.append(svg('text', { x: at, y: height - 8, 'text-anchor': 'middle' }, bin.tick));
    });

    highlight = (index) => {
      selected = index;
      marks.forEach((mark, i) =>
        mark.setAttribute('opacity', index == null || index === i ? 1 : 0.45),
      );
      readout.replaceChildren(
        ...(index == null ? ['Hover or tap a bar for its values'] : text(index, mode)),
      );
    };
    // The whole height reacts, so that small bars can be reached
    bins.forEach((bin, index) => {
      const area = svg('rect', {
        x: left(bin, index),
        width: barWidth(bin),
        y: TOP,
        height: height - TOP - BOTTOM,
        fill: 'transparent',
      });
      area.addEventListener('mouseenter', () => highlight(index));
      area.addEventListener('click', () => highlight(index));
      chart.append(area);
    });
    chart.addEventListener('mouseleave', () => highlight(null));
    holder.replaceChildren(chart);
    highlight(selected);
  }

  // The chart fills the height that its panel has
  new ResizeObserver(() => {
    if (!holder.clientWidth) return;
    if (holder.clientWidth !== holderWidth) {
      holderWidth = holder.clientWidth;
      reserveHeight(
        readout,
        bins.flatMap((_, index) => MODES.map((name) => text(index, name))),
      );
      holderHeight = 0;
    }
    if (holder.clientHeight !== holderHeight) {
      holderHeight = holder.clientHeight;
      draw();
    }
  }).observe(holder);

  return h(
    'section',
    { class: 'p ch' },
    h('div', { class: 'ph' }, h('h2', {}, title), h('div', {}, buttons)),
    holder,
    readout,
  );
}

// --- Running total -------------------------------------------------------------------

function shortNumber(value) {
  if (value >= 1e6) return `${+(value / 1e6).toFixed(2)}M`;
  if (value >= 1e3) return `${+(value / 1e3).toFixed(1)}K`;
  return String(value);
}

// A total over time, one step per event, counted when the event ends
export function runningTotalChart(title, unit, valueOf) {
  const WIDTH = 520;
  const HEIGHT = 230;
  const LEFT = 44;
  const RIGHT = 10;
  const TOP = 10;
  const BOTTOM = 24;
  const holder = h('div');
  const readout = readoutLine();

  function setResults(results) {
    if (!results.length) {
      holder.replaceChildren(
        h('p', { class: 'mu', style: 'padding:0 6px' }, 'No events to show'),
      );
      readout.textContent = '';
      return;
    }
    const inOrder = [...results].sort((a, b) => a.event.end - b.event.end);
    let total = 0;
    const points = inOrder.map((result) => ({
      event: result.event,
      time: +result.event.end,
      total: (total += valueOf(result)),
    }));
    const first = Math.min(...inOrder.map((result) => +result.event.start));
    const last = points.at(-1).time;

    // About four lines, at round numbers
    const rough = Math.max(1, total) / 4;
    const magnitude = 10 ** Math.floor(Math.log10(rough));
    const step = Math.max(
      1,
      [1, 2, 2.5, 5, 10].find((size) => size * magnitude >= rough) * magnitude,
    );
    const top = Math.ceil(Math.max(1, total) / step) * step;
    const x = (time) => LEFT + ((WIDTH - LEFT - RIGHT) * (time - first)) / (last - first);
    const y = (value) => TOP + (HEIGHT - TOP - BOTTOM) * (1 - value / top);

    const chart = svg('svg', {
      viewBox: `0 0 ${WIDTH} ${HEIGHT}`,
      role: 'img',
      'aria-label': `${title}: ${number(total)} ${unit} over ${number(inOrder.length)} events. The table below lists every event.`,
    });
    for (let value = 0; value <= top + 1e-9; value += step) {
      chart.append(
        svg('line', {
          x1: LEFT,
          x2: WIDTH - RIGHT,
          y1: y(value),
          y2: y(value),
          stroke: 'var(--ln)',
        }),
        svg(
          'text',
          { x: LEFT - 6, y: y(value) + 4, 'text-anchor': 'end' },
          shortNumber(value),
        ),
      );
    }

    const byYear = last - first > DAY * 500;
    const start = new Date(first);
    const ticks = [];
    for (
      let date = new Date(start.getFullYear(), byYear ? 0 : start.getMonth(), 1);
      +date <= last;
      date = byYear
        ? new Date(date.getFullYear() + 1, 0, 1)
        : new Date(date.getFullYear(), date.getMonth() + 1, 1)
    ) {
      if (+date >= first) ticks.push(date);
    }
    const every = Math.ceil(ticks.length / 6);
    ticks
      .filter((_, index) => index % every === 0)
      .forEach((date) => {
        const at = x(+date);
        if (at >= WIDTH - 30) return;
        chart.append(
          svg('line', {
            x1: at,
            x2: at,
            y1: HEIGHT - BOTTOM,
            y2: HEIGHT - BOTTOM + 4,
            stroke: 'var(--mu)',
          }),
          svg(
            'text',
            { x: at, y: HEIGHT - 6, 'text-anchor': at < LEFT + 20 ? 'start' : 'middle' },
            byYear ? date.getFullYear() : yearAndMonth(date),
          ),
        );
      });

    const steps = points.map((p) => `H${x(p.time).toFixed(1)}V${y(p.total).toFixed(1)}`);
    const cursor = svg('line', {
      y1: TOP,
      y2: HEIGHT - BOTTOM,
      stroke: 'var(--mu)',
      visibility: 'hidden',
    });
    const dot = svg('circle', {
      r: 4,
      fill: 'var(--ac)',
      stroke: 'var(--pn)',
      'stroke-width': 2,
      visibility: 'hidden',
    });
    chart.append(
      svg('path', {
        class: 'run',
        d: `M${x(first)} ${y(0)}${steps.join('')}`,
        fill: 'none',
        stroke: 'var(--ac)',
        'stroke-width': 2,
        'stroke-linejoin': 'round',
      }),
      cursor,
      dot,
    );

    const show = (point) => {
      for (const mark of [cursor, dot]) {
        mark.setAttribute('visibility', point ? 'visible' : 'hidden');
      }
      if (!point) {
        readout.textContent = 'Hover or tap the chart to see a date';
        return;
      }
      const at = x(point.time);
      cursor.setAttribute('x1', at);
      cursor.setAttribute('x2', at);
      dot.setAttribute('cx', at);
      dot.setAttribute('cy', y(point.total));
      readout.replaceChildren(
        figure(day(point.event.end)),
        `, after ${point.event.name}: `,
        figure(number(point.total)),
        ` ${point.total === 1 ? unit.replace(/s$/, '') : unit}`,
      );
    };
    const follow = (pointer) => {
      const at = pointerPosition(chart, pointer, WIDTH).x;
      const distance = (p) => Math.abs(x(p.time) - at);
      show(points.reduce((best, p) => (distance(p) < distance(best) ? p : best)));
    };
    chart.addEventListener('pointermove', follow);
    chart.addEventListener('click', follow);
    chart.addEventListener('pointerleave', (pointer) => {
      if (pointer.pointerType === 'mouse') show(null);
    });
    holder.replaceChildren(chart);
    show(null);
  }

  return {
    setResults,
    box: h(
      'section',
      { class: 'p' },
      h('h2', {}, title),
      h('div', { style: 'padding:8px 4px 0' }, holder),
      readout,
    ),
  };
}

// --- Join time against trophies ------------------------------------------------------

// A grid. Each column is shaded by the share of the players who joined at that time
export function joinTimeGrid(event, { step, edges, counts, medians }) {
  const HEIGHT = 320;
  const LEFT = 44;
  const RIGHT = 8;
  const TOP = 8;
  const BOTTOM = 24;
  const holder = h('div', { style: 'padding:8px 4px 0;min-height:328px' });
  const readout = readoutLine();
  const totals = counts.map((column) => column.reduce((a, b) => a + b, 0));
  const highestShare = Math.max(
    ...counts.flatMap((column, i) => column.map((count) => (totals[i] ? count / totals[i] : 0))),
  );
  const lowest = Math.log10(edges[0]);
  const logRange = Math.log10(edges.at(-1)) - lowest;

  function text(column, band) {
    const count = counts[column][band];
    const from = edges[band];
    // Trophies only come in tens
    const to = edges[band + 1] - 10;
    return [
      figure(`${column * step}–${Math.min(event.hours, (column + 1) * step)}`),
      ' hours after the start (median ',
      figure(number(medians[column])),
      ' trophies): ',
      ...players(count),
      ' (',
      figure(`${((count / totals[column]) * 100).toFixed(2)}%`),
      ') got ',
      figure(to === from ? number(from) : `${number(from)}–${number(to)}`),
      ' trophies',
    ];
  }

  const idle = () => {
    readout.textContent = 'Hover or tap a square for its values';
  };

  function draw() {
    const width = Math.max(300, (holder.clientWidth || 1100) - 8);
    const columnWidth = (width - LEFT - RIGHT) / counts.length;
    const y = (trophies) =>
      TOP + (HEIGHT - TOP - BOTTOM) * (1 - (Math.log10(trophies) - lowest) / logRange);
    const summary = medians
      .map((median, i) => `${i * step} hours ${number(median)}`)
      .join(', ');
    const chart = svg('svg', {
      viewBox: `0 0 ${width} ${HEIGHT}`,
      role: 'img',
      'aria-label': `Trophies by join time. Median trophies by time joined: ${summary}`,
    });
    for (let power = 1; power < 7; power++) {
      const trophies = 10 ** power;
      if (trophies < edges[0] || trophies > edges.at(-1)) continue;
      chart.append(
        svg('line', {
          x1: LEFT,
          x2: width - RIGHT,
          y1: y(trophies),
          y2: y(trophies),
          stroke: 'var(--ln)',
        }),
        svg(
          'text',
          { x: LEFT - 6, y: y(trophies) + 4, 'text-anchor': 'end' },
          trophies < 1000 ? trophies : `${trophies / 1000}K`,
        ),
      );
    }
    counts.forEach((column, i) => {
      const x = LEFT + i * columnWidth;
      column.forEach((count, band) => {
        if (!count) return;
        const opacity = 0.06 + (0.94 * count) / totals[i] / highestShare;
        chart.append(
          svg('rect', {
            class: 'hc',
            x: x + 0.5,
            y: y(edges[band + 1]) + 0.5,
            width: columnWidth - 1,
            height: Math.max(1, y(edges[band]) - y(edges[band + 1]) - 1),
            fill: 'var(--ac)',
            'fill-opacity': opacity.toFixed(3),
          }),
        );
      });
      if ((i * step) % 24 === 0) {
        chart.append(
          svg(
            'text',
            { x, y: HEIGHT - 7, 'text-anchor': i ? 'middle' : 'start' },
            `${i * step}h`,
          ),
        );
      }
    });
    const medianLine = medians
      .map((median, i) => {
        if (median == null) return '';
        // The lowest band starts at 10, so a median of 0 is drawn at the bottom
        const at = y(Math.max(edges[0], median)).toFixed(1);
        return `M${(LEFT + i * columnWidth + 1).toFixed(1)} ${at}h${(columnWidth - 2).toFixed(1)}`;
      })
      .join('');
    chart.append(
      svg('path', { d: medianLine, stroke: 'var(--pn)', 'stroke-width': 5 }),
      svg('path', { class: 'hm', d: medianLine, stroke: 'var(--tx)', 'stroke-width': 2.5 }),
    );

    const follow = (pointer) => {
      const at = pointerPosition(chart, pointer, width);
      const column = Math.floor((at.x - LEFT) / columnWidth);
      const band = edges.findIndex(
        (edge, i) => i < edges.length - 1 && at.y <= y(edge) && at.y > y(edges[i + 1]),
      );
      if (!totals[column] || band < 0) idle();
      else readout.replaceChildren(...text(column, band));
    };
    chart.addEventListener('pointermove', follow);
    chart.addEventListener('click', follow);
    chart.addEventListener('pointerleave', (pointer) => {
      if (pointer.pointerType === 'mouse') idle();
    });
    holder.replaceChildren(chart);
    idle();
  }

  onWidthChange(holder, () => {
    const texts = counts.flatMap((column, i) =>
      medians[i] == null ? [] : column.map((_, band) => text(i, band)),
    );
    reserveHeight(readout, texts);
    draw();
  });
  return h(
    'section',
    { class: 'p' },
    h('h2', {}, 'Trophies by join time (log)'),
    h(
      'div',
      { class: 'key' },
      h(
        'span',
        {},
        h('i', { class: 'ramp' }),
        'Share of the players who joined at that time',
      ),
      h('span', {}, h('i', { class: 'l', style: 'background:var(--tx)' }), 'Median'),
    ),
    holder,
    readout,
  );
}
