// Each HTML fragment has been escaped by the same renderer as the static first page.
function comparisonRows(table) {
  const rows = Array.from(table.tBodies[0].querySelectorAll('tr[data-target]'), row => {
    const detail = document.getElementById(row.dataset.target);
    return { ...row.dataset, html: row.outerHTML + (detail?.outerHTML || '') };
  });
  const extra = document.getElementById(table.id + '-index');
  if (!extra) return rows;
  return rows.concat(deferredRows(extra));
}
