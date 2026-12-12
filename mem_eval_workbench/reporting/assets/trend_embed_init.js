(function () {
  const root = document.documentElement;
  const framed = window.self !== window.top;
  if (!framed && new URLSearchParams(location.search).get('embed') !== '1') return;
  root.classList.add('is-embed');
  if (!framed) return;

  // The report sandbox blocks parent DOM access. The iframe inherits its
  // embedding element's used color scheme, including live workbench toggles.
  const scheme = window.matchMedia('(prefers-color-scheme: dark)');
  const sync = () => { root.dataset.theme = scheme.matches ? 'dark' : 'light'; };
  sync();
  scheme.addEventListener('change', sync);
})();
