(function () {
  var embedInit = function () {
    try {
      var inFrame = false;
      try {
        inFrame = window.self !== window.top;
      } catch (e) {
        inFrame = true;
      }
      if (inFrame || /[?&]embed=1(?:&|$)/.test(location.search)) {
        document.documentElement.classList.add('is-embed');
        document.documentElement.setAttribute('data-theme', 'light');
      }
    } catch (e) {}
  };
  embedInit();
})();
