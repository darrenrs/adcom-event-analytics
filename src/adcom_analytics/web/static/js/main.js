// Chooses the page for the address, and runs the parts that every page has.

import { openLinksHere } from './address.js';
import { LoadError, loadDaemonStatus, loadSite } from './data.js';
import { $, h } from './dom.js';
import { aggregatePage } from './pages/aggregate.js';
import { allEventsPage } from './pages/all-events.js';
import { eventPage } from './pages/event.js';
import { homePage } from './pages/home.js';
import { historyPage, playerPage } from './pages/player.js';

const main = $('#main');

// --- Pages ---------------------------------------------------------------------------

function show(content) {
  $('#tip').hidden = true;
  main.replaceChildren(...content.filter(Boolean));
  window.scrollTo(0, 0);
}

// The page, and the tab it belongs to. website.py has the same list of addresses
function pageFor(path) {
  if (path === '/') return [homePage, '/'];
  if (path === '/events') return [allEventsPage, '/events'];
  if (path === '/history') return [() => historyPage(null, show), '/history'];
  if (path === '/aggregate') return [aggregatePage, '/aggregate'];
  const [, name, digits] = path.match(/^\/(event|history|player)\/(\d+)$/) ?? [];
  const id = Number(digits);
  if (name === 'event') return [() => eventPage(id), '/events'];
  if (name === 'history') return [() => historyPage(id, show), '/history'];
  if (name === 'player') return [() => playerPage(id), '/aggregate'];
  return [missingPage, null];
}

function missingPage() {
  throw new LoadError('There is no page at this address.');
}

let latest = 0;

async function openPage() {
  const request = ++latest;
  const [page, tab] = pageFor(location.pathname);
  document.querySelectorAll('nav a').forEach((link) => {
    if (link.pathname === tab) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  let content;
  try {
    await loadSite();
    content = await page();
  } catch (problem) {
    console.error(problem);
    const text = problem instanceof LoadError ? problem.message : null;
    content = [
      h('h1', {}, 'This page could not be loaded'),
      h('p', { class: 'note' }, text ?? 'Something went wrong. Try again later.'),
    ];
  }
  // The visitor may have opened another page in the meantime
  if (request === latest) show(content);
}

window.addEventListener('popstate', openPage);
openLinksHere();
openPage();

// --- Whether the services that save and import results are running --------------------

async function showStatus() {
  if (document.hidden) return;
  const daemon = await loadDaemonStatus().catch(() => null);
  $('#status').replaceChildren(
    ...(daemon ? ['Daemon: ', h('span', { class: daemon }, daemon)] : []),
  );
}

showStatus();
setInterval(showStatus, 60_000);
document.addEventListener('visibilitychange', showStatus);

// --- Tooltips: any element with data-tip ---------------------------------------------

const tip = $('#tip');

function showTip({ target }) {
  const owner = target.closest?.('[data-tip]');
  tip.hidden = !owner;
  if (!owner) return;
  tip.textContent = owner.dataset.tip;
  const box = owner.getBoundingClientRect();
  const left = box.x + box.width / 2 - tip.offsetWidth / 2;
  const above = box.y > tip.offsetHeight + 12;
  tip.style.left = `${Math.max(6, Math.min(innerWidth - tip.offsetWidth - 6, left))}px`;
  tip.style.top = `${above ? box.y - tip.offsetHeight - 6 : box.bottom + 6}px`;
}

for (const type of ['pointerover', 'focusin', 'click']) window.addEventListener(type, showTip);
window.addEventListener('scroll', () => (tip.hidden = true), true);
