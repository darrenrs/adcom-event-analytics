// Links between pages change the address without loading the whole site again.
//
// The site may be in a folder of a domain. website.py puts that folder in the page's <base>,
// so addresses in the code are written without a slash at the start: event/406.

const folder = new URL(document.baseURI).pathname;

// The address inside the site: "" is the home page
export const pathOf = ({ pathname }) =>
  pathname.startsWith(folder) ? pathname.slice(folder.length) : null;

export function goTo(path) {
  if (path !== pathOf(location)) window.history.pushState(null, '', folder + path);
  // The browser sends the same event for its back and forward buttons
  window.dispatchEvent(new PopStateEvent('popstate'));
}

export function openLinksHere() {
  document.addEventListener('click', (click) => {
    const link = click.target.closest?.('a[href]');
    // Leaves new tabs and windows to the browser
    const special = click.ctrlKey || click.metaKey || click.shiftKey || click.altKey;
    if (!link || special || click.button !== 0 || click.defaultPrevented) return;
    if (link.origin !== location.origin || pathOf(link) === null) return;
    click.preventDefault();
    goTo(pathOf(link));
  });
}
