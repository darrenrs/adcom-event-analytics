// Loads the site's data files. Their names change with their content, so the browser can
// keep them, and /api/site names the current ones.

import { statusByDate, typeOfHours } from './rules.js';

const CHECK_AGAIN_AFTER = 5 * 60 * 1000;
const NO_TIME = 0xffffffff;
const NO_LINK = 0x80000000;

// Filled by loadSite()
export const site = { events: [], uniquePlayers: 0, updatedAt: null, icons: null };

const eventsByNumber = new Map();
const files = new Map();
let current = {};
let checkedAt = 0;

export class LoadError extends Error {}

async function request(address, options) {
  let response;
  try {
    response = await fetch(address, options);
  } catch {
    throw new LoadError('The site could not be reached. Check your connection.');
  }
  if (response.ok) return response;
  const body = await response.json().catch(() => ({}));
  throw new LoadError(body.error ?? 'Something went wrong. Try again later.');
}

// Every file is only downloaded once while the page is open
function dataFile(name, read) {
  if (!files.has(name)) {
    const file = request(`/data/${name}`).then(read);
    file.catch(() => files.delete(name));
    files.set(name, file);
  }
  return files.get(name);
}

const json = (response) => response.json();

// Loads the list of events, and again if the site has newer data
export async function loadSite() {
  if (Date.now() - checkedAt < CHECK_AGAIN_AFTER) return;
  const latest = await (await request('/api/site')).json();
  if (latest.events !== current.events) useEvents(await dataFile(latest.events, json));
  current = latest;
  checkedAt = Date.now();
}

export const loadDaemonStatus = async () =>
  (await (await request('/api/status')).json()).daemon;

function useEvents(data) {
  eventsByNumber.clear();
  const icons = data.icons ?? { events: [], players: [], playerColumns: 1 };
  const themes = new Map(icons.events.map(([id, name], index) => [id, { name, index }]));
  site.icons = {
    eventPicture: icons.eventIcons,
    eventCount: icons.events.length,
    playerPicture: icons.playerIcons,
    playerColumns: icons.playerColumns,
    players: new Map(icons.players.map(([id, name], index) => [id, { name, index }])),
  };
  site.uniquePlayers = data.uniquePlayers;
  site.updatedAt = data.updatedAt && new Date(data.updatedAt);
  site.events = data.events.map((row) => {
    const start = new Date(row.start);
    const end = new Date(row.end);
    const hours = Math.round((end - start) / 3600000);
    const event = {
      ...row,
      start,
      end,
      hours,
      type: typeOfHours(hours),
      name: themes.get(row.theme)?.name ?? row.theme,
      icon: themes.get(row.theme)?.index ?? null,
      importedAt: row.importedAt && new Date(row.importedAt),
      detailsAt: row.detailsAt && new Date(row.detailsAt),
      get status() {
        return row.state ?? statusByDate(event);
      },
    };
    eventsByNumber.set(event.number, event);
    return event;
  });
}

export const eventByNumber = (number) => eventsByNumber.get(number);

export const loadAggregate = () => dataFile(current.aggregate, json);

export const loadEventDetails = (event) => dataFile(event.details, json);

export const loadEventTable = (event) =>
  dataFile(event.table, async (response) => readTable(await response.arrayBuffer()));

// One result: what every table of results reads. event_files.py describes the file
function readTable(buffer) {
  const [length, topScore] = new Uint32Array(buffer, 0, 2);
  let offset = 8;
  const column = (Type) => {
    const values = new Type(buffer, offset, length);
    offset += values.byteLength;
    return values;
  };
  const drop = column(Uint32Array);
  const step = column(Uint32Array);
  const playerNumber = column(Uint32Array);
  const seconds = column(Uint32Array);
  const avatar = column(Uint16Array);
  const shortboard = column(Uint16Array);
  const rank = column(Uint8Array);
  const group = column(Uint8Array);
  const shortboardPlace = column(Uint8Array);
  const shortboardSize = column(Uint8Array);
  let trophies = topScore;
  let place = 0;
  return Array.from({ length }, (_, i) => {
    trophies -= drop[i];
    place += step[i];
    const hasLink = playerNumber[i] < NO_LINK && playerNumber[i] > 0;
    return {
      trophies,
      place,
      player: playerNumber[i] % NO_LINK,
      link: hasLink ? playerNumber[i] : null,
      rank: rank[i] || null,
      avatar: avatar[i],
      group: group[i],
      shortboard: shortboard[i],
      shortboardPlace: shortboardPlace[i] || null,
      shortboardSize: shortboardSize[i],
      seconds: seconds[i] === NO_TIME ? null : seconds[i],
    };
  });
}

// --- One player ----------------------------------------------------------------------

const playersByNumber = new Map();

function readPlayer(data) {
  const player = {
    number: data.number,
    link: data.link ? data.number : null,
    archivedEventsKnown: data.archivedEventsKnown,
    results: data.results
      .map((row) => ({
        event: eventByNumber(row[0]),
        place: row[1],
        players: row[2],
        trophies: row[3],
        rank: row[4] || null,
        avatar: row[5],
        group: row[6],
        shortboard: row[7],
        shortboardPlace: row[8] || null,
        shortboardSize: row[9],
        seconds: row[10],
      }))
      .filter((result) => result.event),
  };
  if (player.link) playersByNumber.set(player.link, player);
  return player;
}

// The ID is sent in the body, so that it is not part of any address
export async function findPlayer(playFabId) {
  const response = await request('/api/player', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ playFabId }),
  });
  return readPlayer(await response.json());
}

export async function loadPlayer(number) {
  return (
    playersByNumber.get(number) ??
    readPlayer(await (await request(`/api/player/${number}`)).json())
  );
}

// Your own history, once looked up, for "Jump to me" on event pages. Not saved anywhere
let yourself = null;
export const setYourself = (player) => (yourself = player);
export const getYourself = () => yourself;
