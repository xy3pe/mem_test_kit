document.addEventListener('DOMContentLoaded', () => {
  const table = document.getElementById('q-detail-table');
  if (!table?.tHead) return;
  const panel = table.parentElement;
  let labelled = false;
  function fitQuestions() {
    const width = panel.clientWidth;
    const grouped = width < 920 || (width < 1440 && table.dataset.view === 'all');
    if (grouped && !labelled) {
      const headings = Array.from(table.tHead.rows[0].cells, th => th.textContent.trim());
      table.querySelectorAll('tr.q-row').forEach(row => {
        Array.from(row.cells).forEach((cell, i) => { cell.dataset.heading = headings[i]; });
      });
      labelled = true;
    }
    table.classList.toggle('q-fields', grouped);
  }
  table.addEventListener("questionsrendered", () => { labelled = false; fitQuestions(); });
  new MutationObserver(fitQuestions).observe(table, {attributes:true, attributeFilter:['data-view']});
  new ResizeObserver(fitQuestions).observe(panel);
  fitQuestions();
});
