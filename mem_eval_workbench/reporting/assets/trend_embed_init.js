(function () {
  const root = document.documentElement;
  const framed = window.self !== window.top;
  if (!framed && new URLSearchParams(location.search).get('embed') !== '1') return;
  root.classList.add('is-embed');
  if (!framed) return;
  // Same-origin workbench embeds inherit live theme changes. Other reports keep their own theme.
  let parentRoot;
  try {
    parentRoot = window.parent.document.documentElement;
  } catch {
    return;
  }
  const sync = () => {
    const theme = parentRoot.dataset.theme;
    if (theme !== 'dark' && theme !== 'light') return;
    root.dataset.theme = theme;
    const tokens = getComputedStyle(parentRoot);
    for (const key of ['ink', 'ink-2', 'muted', 'accent', 'accent-hover', 'surface-2', 'surface-hover', 'line', 'line-strong']) {
      root.style.setProperty('--' + key, tokens.getPropertyValue('--' + key));
    }
  };
  sync();
  const observer = new MutationObserver(sync);
  observer.observe(parentRoot, {attributes: true, attributeFilter: ['data-theme']});
  window.addEventListener('pagehide', () => observer.disconnect(), {once: true});
})();
