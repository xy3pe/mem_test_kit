(function () {
  var copyBtn = document.getElementById('copy-yaml-btn');
  var yamlPre = document.getElementById('snapshot-yaml-pre');
  if (copyBtn && yamlPre && navigator.clipboard) {
    copyBtn.addEventListener('click', function () {
      navigator.clipboard.writeText(yamlPre.textContent || '').then(function () {
        var old = copyBtn.textContent;
        copyBtn.textContent = '已复制';
        setTimeout(function () {
          copyBtn.textContent = old;
        }, 1200);
      });
    });
  }
})();
