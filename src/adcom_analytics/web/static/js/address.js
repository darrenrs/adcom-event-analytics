// Links between pages change the address without loading the whole site again.

export function goTo(path) {
  if (path !== location.pathname) window.history.pushState(null, '', path);
  // The browser sends the same event for its back and forward buttons
  window.dispatchEvent(new PopStateEvent('popstate'));
}

export function openLinksHere() {
  document.addEventListener('click', (click) => {
    const link = click.target.closest?.('a[href^="/"]');
    // Leaves new tabs and windows to the browser
    const special = click.ctrlKey || click.metaKey || click.shiftKey || click.altKey;
    if (!link || special || click.button !== 0 || click.defaultPrevented) return;
    click.preventDefault();
    goTo(link.pathname);
  });
}
