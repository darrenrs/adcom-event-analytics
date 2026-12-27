// Small helpers for building the page without a framework.

export const $ = (selector, root = document) => root.querySelector(selector);

function isContent(child) {
  return child != null && child !== false;
}

// h('a', {href: '/events', onclick() {}}, 'Events', ...) makes an element. Attributes that are
// null or false are left out, and content can be nested lists.
export function h(tag, attributes = {}, ...content) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name.startsWith('on')) element.addEventListener(name.slice(2), value);
    else if (value != null && value !== false) {
      element.setAttribute(name, value === true ? '' : value);
    }
  }
  element.append(...content.flat(Infinity).filter(isContent));
  return element;
}

export function svg(tag, attributes, text) {
  const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  if (text != null) element.textContent = text;
  return element;
}

export const muted = (text) => h('span', { class: 'mu' }, text);
export const srOnly = (text) => h('span', { class: 'sr' }, text);

// Calls draw again whenever the element gets another width
export function onWidthChange(element, draw) {
  let width = 0;
  new ResizeObserver(() => {
    if (element.clientWidth === width) return;
    width = element.clientWidth;
    draw();
  }).observe(element);
}

const textOf = (content) => content.map((part) => part.textContent ?? part).join('');

// Makes room for the longest text a readout can show, so that nothing moves while hovering
export function reserveHeight(readout, texts) {
  const longest = texts.reduce(
    (best, text) => (textOf(text).length > textOf(best).length ? text : best),
    [],
  );
  const current = [...readout.childNodes];
  readout.style.minHeight = '';
  readout.replaceChildren(...longest);
  readout.style.minHeight = `${readout.offsetHeight}px`;
  readout.replaceChildren(...current);
}
