// Only join the markup needed for the requested page or CSV record.
function deferredRows(element) {
  const {tags, rows} = JSON.parse(element.textContent);
  element.remove();
  function decode(parts) {
    return parts.map(part => typeof part === 'number' ? tags[part] : part).join('');
  }
  for (const item of rows) {
    for (const field of ['row', 'html', 'detail']) {
      const parts = item[field];
      if (Array.isArray(parts)) Object.defineProperty(item, field, {get: () => decode(parts)});
    }
  }
  return rows;
}
