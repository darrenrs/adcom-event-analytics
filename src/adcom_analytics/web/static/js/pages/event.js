import { barChart, joinTimeGrid } from '../charts.js';
import {
  LoadError,
  eventByNumber,
  getYourself,
  loadEventDetails,
  loadEventTable,
} from '../data.js';
import { $, h } from '../dom.js';
import { eventTimes, figure, moment, number, ordinal, percent } from '../format.js';
import {
  asterisk,
  countOverMaximum,
  eventIcon,
  groupSymbol,
  groupWithTip,
  heading,
  info,
  labelledPlayerIcon,
  muted,
  note,
  overMaximumNote,
  panel,
  playerIcon,
  playerIconName,
  playerLink,
  rankColumn,
  shortboardColumn,
  shortboardPlaceColumn,
  statistics,
  statusText,
  timeColumn,
  topColumn,
  trophiesColumn,
} from '../parts.js';
import {
  EVENT_TYPES,
  SHORTBOARD_GROUPS,
  STATUSES,
  isOverMaximum,
  playerName,
  trophiesAt,
} from '../rules.js';
import { countOf, field, select, table } from '../table.js';

export async function eventPage(eventNumber) {
  const event = eventByNumber(eventNumber);
  if (!event) throw new LoadError('There is no event with this number.');
  const top = [title(event), facts(event)];
  if (!event.table) return top;
  const [details, results] = await Promise.all([
    loadEventDetails(event),
    loadEventTable(event),
  ]);
  const below =
    event.status === 'archived'
      ? playersSection(event, results)
      : fullStatistics(event, results, details);
  return [...top, ...below];
}

// --- Top of the page -----------------------------------------------------------------

const title = (event) =>
  h(
    'h1',
    { class: 'eh' },
    eventIcon(event, 32),
    h('span', { class: 'et' }, event.name, asterisk(event)),
    h('span', { class: 'mu f' }, event.guid),
  );

function detailsUpdated(event) {
  if (event.detailsAt) return figure(moment(event.detailsAt));
  if (event.detailsState === 'queued') return muted('Waiting for its turn');
  if (event.detailsState === 'inProgress') return muted('In progress');
  if (event.importedAt) return muted('Not needed, included in the results file');
  return '–';
}

function facts(event) {
  const row = (label, ...value) =>
    h('tr', {}, h('th', { scope: 'row' }, label), h('td', {}, value));
  return h(
    'div',
    { class: 't kvb' },
    h(
      'table',
      { class: 'kv', style: 'margin:0' },
      h(
        'tbody',
        {},
        row('Theme ID', figure(event.theme)),
        row('Date', eventTimes(event)),
        row('Duration', figure(number(event.hours)), ' hours'),
        row('Event Type', EVENT_TYPES[event.type].name),
        row('Status', statusText(event), info(STATUSES[event.status][1])),
        row('Total players', event.players ? figure(number(event.players)) : '–'),
        event.status === 'archived' &&
          row(
            'Records saved',
            figure(number(event.saved)),
            ' ',
            muted(`${percent(event.saved, event.players)} of players`),
          ),
        row(
          'Results last updated',
          event.importedAt ? figure(moment(event.importedAt)) : '–',
        ),
        row('Player details last updated', detailsUpdated(event)),
        row(
          [
            'Maximum trophies',
            info(
              'Reached with a perfect capsule opening strategy, maxed cards and 365 days of warps. Higher values are theoretically possible but not realistic. RevRushes are considered in this estimate.',
            ),
          ],
          figure(number(event.maximum)),
        ),
        event.notice && row('Issue notice', h('span', { class: 'err' }, event.notice)),
      ),
    ),
  );
}

// --- Statistics ----------------------------------------------------------------------

function median(sorted) {
  const middle = sorted.length >> 1;
  if (!sorted.length) return null;
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

const mean = (values) => values.reduce((a, b) => a + b, 0) / values.length;

// Players and their trophies for each value of a column. Results are sorted by trophies
function groupBy(results, key) {
  const groups = new Map();
  for (const result of results) {
    if (!result[key]) continue;
    if (!groups.has(result[key])) groups.set(result[key], []);
    groups.get(result[key]).push(result.trophies);
  }
  return [...groups].map(([value, trophies]) => ({
    value,
    players: trophies.length,
    max: trophies[0],
    min: trophies.at(-1),
    median: median(trophies),
    // Trophies only come in tens
    mean: Math.round(mean(trophies) / 10) * 10,
  }));
}

function fullStatistics(event, results, details) {
  const trophies = results.map((result) => result.trophies);
  const ranks = groupBy(results, 'rank').sort((a, b) => a.value - b.value);
  const icons = groupBy(results, 'avatar');
  const everyRank = results
    .map((result) => result.rank)
    .filter(Boolean)
    .sort((a, b) => a - b);

  // An event only has the sections that it has data for
  const sections = [
    [
      'Statistics',
      [
        statistics([
          ['Total trophies', number(trophies.reduce((a, b) => a + b, 0))],
          ['Records saved', number(event.saved)],
          ['Median trophies', number(Math.round(median(trophies)))],
          ['Mean trophies', number(Math.round(mean(trophies)))],
          everyRank.length > 0 && ['Median rank', number(median(everyRank))],
          everyRank.length > 0 && ['Mean rank', mean(everyRank).toFixed(2)],
        ]),
        h(
          'div',
          { class: 'g' },
          bracketPanel(event, results),
          trophyChart(event, trophies),
        ),
        (details.joined || details.heat) &&
          h(
            'div',
            { class: 'g' },
            details.joined && joinTimeChart(event, details.joined),
            details.heat && joinTimeGrid(event, details.heat),
          ),
      ],
    ],
    details.shortboards?.length && ['Shortboards', shortboards(details.shortboards)],
    ranks.length && ['Ranks and icons', ranksAndIcons(event, ranks, icons)],
  ].filter(Boolean);

  const names = [...sections.map(([name]) => name), 'Players'];
  return [
    h(
      'p',
      { class: 'jump' },
      muted('Jump to'),
      names.map((name) =>
        h(
          'button',
          { class: 'lk', onclick: () => $(`#${sectionId(name)}`).scrollIntoView() },
          name,
        ),
      ),
    ),
    ...sections.flatMap(([name, content]) => [
      heading(name, { id: sectionId(name) }),
      ...content,
    ]),
    ...playersSection(event, results),
  ].filter(Boolean);
}

const sectionId = (name) => `s-${name.replaceAll(' ', '-')}`;

function bracketPanel(event, results) {
  const byShare = [1, 5, 10, 25, 50, 75].map((share) => [
    `Top ${share}%`,
    Math.floor((event.players * share) / 100),
  ]);
  const rows = [
    ['Champion', 1],
    ['Top 5', 5],
    ['Top 25', 25],
    ['Top 100', 100],
    ...byShare,
  ].map(([bracket, place]) => ({
    bracket,
    place: Math.max(1, place),
    trophies: trophiesAt(results, Math.max(1, place)),
  }));
  return h(
    'section',
    { class: 'p bk' },
    h('h2', {}, 'Trophies needed for each bracket'),
    table({
      rows,
      columns: [
        { key: 'bracket', label: 'Bracket', render: (row) => row.bracket },
        {
          key: 'place',
          label: 'Threshold',
          numeric: true,
          render: (row) => ordinal(row.place),
        },
        {
          key: 'trophies',
          label: 'Trophies',
          numeric: true,
          render: (row) => (row.trophies == null ? '–' : number(row.trophies)),
        },
      ],
    }).box,
  );
}

function trophyChart(event, trophies) {
  // Ten bars for each power of ten. Trophies only come in tens, so every bar starts and
  // ends on a multiple of 10
  const edges = [];
  for (let i = 10; ; i++) {
    const edge = Math.round(10 ** (i / 10) / 10) * 10;
    if (edge !== edges.at(-1)) edges.push(edge);
    if (edge > trophies[0] && edges.length > 1) break;
  }
  const lowest = Math.log10(edges[0]);
  const range = Math.log10(edges.at(-1)) - lowest;
  const position = (value) => (Math.log10(value) - lowest) / range;
  const bins = edges.slice(0, -1).map((from, i) => {
    const to = edges[i + 1];
    return {
      count: 0,
      end: to,
      from: position(from),
      to: position(to),
      tick: Number.isInteger(Math.log10(from)) ? number(from) : '',
      tickAtEdge: true,
      label: () => [
        figure(to - 10 === from ? number(from) : `${number(from)}–${number(to - 10)}`),
        ' trophies',
      ],
    };
  });
  for (const value of trophies) bins.find((bin) => value < bin.end).count++;
  return barChart(
    'Trophy distribution (log)',
    bins,
    `${number(event.players)} players, median ${number(median(trophies))}, maximum ${number(trophies[0])}.`,
  );
}

function joinTimeChart(event, { step, counts }) {
  const bins = counts.map((count, i) => {
    const from = i * step;
    return {
      count,
      tick: from % 24 === 0 ? `${from}h` : '',
      tickAtEdge: true,
      label: () => [
        figure(`${from}–${Math.min(event.hours, from + step)}`),
        ' hours after the start',
      ],
    };
  });
  return barChart(
    'Hours from the start until players joined',
    bins,
    `${number(counts.reduce((a, b) => a + b, 0))} players.`,
    'had joined by then',
  );
}

function shortboards(groups) {
  const byGroup = table({
    rows: groups,
    sort: 'group',
    columns: [
      {
        key: 'group',
        label: 'Group',
        value: (row) => row.group,
        render: (row) => [
          h('span', { class: 'gs f', 'aria-hidden': 'true' }, groupSymbol(row.group)),
          SHORTBOARD_GROUPS[row.group][1],
        ],
      },
      ...[
        ['shortboards', 'Shortboards'],
        ['players', 'Players'],
        ['median', 'Median'],
      ].map(([key, label]) => ({
        key,
        label,
        numeric: true,
        firstDirection: -1,
        value: (row) => row[key],
      })),
    ],
  });
  const places = Math.max(...groups.map((group) => group.places.length));
  const byPlace =
    places > 0 &&
    table({
      rows: Array.from({ length: places }, (_, i) => ({ place: i + 1 })),
      columns: [
        {
          key: 'place',
          label: 'Place',
          numeric: true,
          render: (row) => ordinal(row.place),
        },
        ...groups.map((group) => ({
          key: `group${group.group}`,
          label: groupWithTip(group.group),
          numeric: true,
          render: (row) => number(group.places[row.place - 1]),
        })),
      ],
    });
  return [
    note(
      'Each shortboard (division) has up to 25 players, matched by Motherland rank or lifetime spending.',
    ),
    h(
      'div',
      { class: 'g' },
      panel('By group', byGroup.box),
      byPlace && panel('Median trophies at each shortboard place', byPlace.box),
    ),
  ];
}

function ranksAndIcons(event, ranks, icons) {
  // Lines from the lowest to the highest score, on a scale of powers of ten
  const lowest = Math.floor(
    Math.log10(Math.max(1, Math.min(...ranks.map((rank) => rank.min)))),
  );
  const highest = Math.max(...ranks.map((rank) => rank.max));
  const powers = Math.max(1, Math.ceil(Math.log10(Math.max(1, highest))) - lowest);
  const position = (value) =>
    `${((Math.log10(Math.max(10 ** lowest, value)) - lowest) / powers) * 100}%`;
  const mark = (className, value, more = '') =>
    h('i', { class: className, style: `left:${position(value)}${more}` });
  const whisker = (rank) =>
    h(
      'div',
      { class: 'wk', 'aria-hidden': 'true', style: `--d:${powers}` },
      mark('l', rank.min, `;right:calc(100% - ${position(rank.max)})`),
      mark('c', rank.min),
      mark('c', rank.max),
      mark('d', rank.median),
      mark('m', rank.mean),
    );
  const scaleLabel = (power) => {
    if (power < 3) return 10 ** power;
    return power < 6 ? `${10 ** (power - 3)}K` : `${10 ** (power - 6)}M`;
  };
  const scale = h(
    'div',
    { class: 'wx' },
    Array.from({ length: powers + 1 }, (_, i) =>
      h('span', { style: `left:${(i / powers) * 100}%` }, scaleLabel(i + lowest)),
    ),
  );

  const countColumns = [
    {
      key: 'players',
      label: 'Players',
      numeric: true,
      firstDirection: -1,
      value: (row) => row.players,
    },
    {
      key: 'share',
      label: '%',
      numeric: true,
      firstDirection: -1,
      value: (row) => row.players,
      render: (row) => percent(row.players, event.players),
    },
  ];
  const trophyColumn = (key, label, firstDirection) => ({
    key,
    label,
    numeric: true,
    firstDirection,
    value: (row) => row[key],
    render: (row) => number(Math.round(row[key])),
  });
  const rankTable = table({
    rows: ranks,
    sort: 'value',
    direction: -1,
    columns: [
      {
        key: 'value',
        label: 'Rank',
        numeric: true,
        firstDirection: -1,
        value: (row) => row.value,
      },
      ...countColumns,
      { key: 'whisker', label: scale, wide: true, render: whisker },
      trophyColumn('min', 'Min', 1),
      trophyColumn('median', 'Median', -1),
      trophyColumn('mean', 'Mean', -1),
      trophyColumn('max', 'Max', -1),
    ],
  });
  const iconTable = table({
    rows: icons,
    sort: 'players',
    direction: -1,
    columns: [
      {
        key: 'icon',
        label: 'Icon',
        render: (row) => [playerIcon(row.value), playerIconName(row.value)],
      },
      ...countColumns,
    ],
  });
  const rankBins = ranks.map((rank) => ({
    count: rank.players,
    tick: rank.value === 1 || rank.value % 5 === 0 ? rank.value : '',
    label: () => ['Rank ', figure(rank.value)],
  }));
  return [
    h(
      'section',
      { class: 'p tall' },
      h('h2', {}, 'Trophies by rank'),
      h(
        'div',
        { class: 'key' },
        h('span', {}, h('i', { class: 'l' }), 'Min to max'),
        h('span', {}, h('i', { class: 'd' }), 'Median'),
        h('span', {}, h('i', { class: 'm' }), 'Mean'),
        h('span', {}, 'Log scale'),
      ),
      rankTable.box,
    ),
    h(
      'div',
      { class: 'g' },
      barChart('Rank', rankBins, `Ranks 1 to ${ranks.at(-1).value}.`),
      panel('Icon', iconTable.box),
    ),
  ];
}

// --- Players -------------------------------------------------------------------------

// Every saved result, with only the columns and filters that the event has data for
function playersSection(event, results) {
  const has = (key) => results.some((result) => result[key]);
  const hasRanks = has('rank');
  const hasIcons = has('avatar');
  const hasShortboards = has('group');
  for (const result of results) result.name ??= playerName(result.player);

  const byName = h('input', {
    type: 'search',
    placeholder: 'e.g. Comrade',
    oninput: () => update(),
  });
  const ranks = [...new Set(results.map((result) => result.rank))]
    .filter(Boolean)
    .sort((a, b) => b - a);
  const byRank = select([['', 'All'], ...ranks.map((rank) => [rank, rank])], () => update());
  const groups = SHORTBOARD_GROUPS.map((group, i) => [i, group?.[1]]).filter(
    ([i]) => i && results.some((result) => result.group === i),
  );
  const byGroup = select([['', 'All'], ...groups], () => {
    byShortboard.value = '';
    updateShortboards();
    update();
  });
  const byShortboard = h('input', {
    type: 'number',
    min: 0,
    inputmode: 'numeric',
    style: 'width:140px',
    'aria-describedby': 'shortboard-count',
    oninput: () => update(),
  });
  const shortboardCount = h('span', {
    id: 'shortboard-count',
    class: 'mu',
    'aria-live': 'polite',
  });
  const counter = h('span', { class: 'mu', 'aria-live': 'polite' });

  // Shortboard IDs start again at 0 for every type, so the type is picked first
  function updateShortboards() {
    byShortboard.disabled = !byGroup.value;
    if (!byGroup.value) {
      byShortboard.placeholder = 'Pick a type first';
      byShortboard.max = '';
      shortboardCount.replaceChildren();
      return;
    }
    const ids = new Set(
      results.filter((r) => r.group === +byGroup.value).map((r) => r.shortboard),
    );
    const highest = Math.max(...ids);
    byShortboard.placeholder = `0 to ${highest}`;
    byShortboard.max = highest;
    shortboardCount.replaceChildren(
      ...countOf(ids.size, 'shortboard'),
      event.status === 'archived' ? ' with saved players' : '',
    );
  }

  const players = table({
    rows: results,
    sort: 'place',
    pageSize: 100,
    isRed: (result) => isOverMaximum(result.trophies, event),
    columns: [
      { key: 'place', label: 'Global Rank', numeric: true, value: (row) => row.place },
      {
        key: 'name',
        label: 'Name',
        render: (row) => [
          hasIcons && labelledPlayerIcon(row.avatar),
          playerLink(row.link, row.name),
        ],
      },
      hasRanks && rankColumn,
      trophiesColumn,
      topColumn(() => event.players),
      hasShortboards && shortboardColumn,
      has('shortboardPlace') && shortboardPlaceColumn,
      timeColumn(() => event),
    ],
  });

  function update() {
    const query = byName.value.trim().toLowerCase();
    const shown = results.filter(
      (result) =>
        (!query || result.name.toLowerCase().includes(query)) &&
        (!byRank.value || result.rank === +byRank.value) &&
        (!byGroup.value || result.group === +byGroup.value) &&
        (byShortboard.value === '' || result.shortboard === +byShortboard.value),
    );
    players.setRows(shown);
    counter.replaceChildren(
      figure(number(shown.length)),
      ' of ',
      figure(number(results.length)),
      ' players',
    );
  }

  // Going to a place, among all players
  const placeInput = h('input', {
    type: 'number',
    min: 1,
    max: event.players,
    inputmode: 'numeric',
    style: 'width:110px',
    'aria-describedby': 'place-error',
    oninput: () => placeError.replaceChildren(),
  });
  const placeError = h('span', { id: 'place-error', class: 'err', 'aria-live': 'polite' });

  function goTo(place) {
    if (!(Number.isInteger(place) && place >= 1 && place <= event.players)) {
      placeError.textContent = `Enter a place from 1 to ${number(event.players)}`;
      return;
    }
    const result = results.find((r) => r.place === place);
    if (!result) {
      placeError.textContent = `Place ${number(place)} was not saved`;
      return;
    }
    placeError.textContent = '';
    for (const input of [byName, byRank, byGroup, byShortboard]) input.value = '';
    updateShortboards();
    update();
    players.jumpTo(result);
  }

  const yourResult = getYourself()?.results.find((result) => result.event === event);
  updateShortboards();
  update();
  return [
    heading('Players', { id: sectionId('Players') }),
    h(
      'div',
      { class: 'bar' },
      hasRanks && field('Rank', byRank),
      field('Name', byName),
      hasShortboards && field('Shortboard Type', byGroup),
      hasShortboards && field('Shortboard ID', byShortboard),
      shortboardCount,
      counter,
    ),
    h(
      'form',
      {
        class: 'bar',
        novalidate: true,
        onsubmit(submit) {
          submit.preventDefault();
          goTo(+placeInput.value);
        },
      },
      field('Place', placeInput),
      h('button', { class: 'b' }, 'Go to place'),
      yourResult &&
        h(
          'button',
          {
            class: 'b',
            type: 'button',
            onclick() {
              placeInput.value = yourResult.place;
              goTo(yourResult.place);
            },
          },
          'Jump to me',
        ),
      placeError,
    ),
    overMaximumNote(countOverMaximum(results, () => event)),
    players.box,
  ].filter(Boolean);
}
