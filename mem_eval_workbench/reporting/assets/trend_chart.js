// Small, shared SVG helpers for the self-contained trend dashboard.
const trendChart = (() => {
  const palette = ['#2563eb', '#0d9488', '#d97706', '#9333ea', '#db2777', '#0284c7', '#64748b'];
  const defaults = new Map([
    ['baseline_top50', [0, '基线 Top 50']],
    ['infer_false_keyword_top50', [1, '关闭推理 · 关键词 Top 50']],
    ['resurface_default_top50', [2, 'Top 50']],
    ['mnemotree_default_top50', [3, 'Top 50']],
  ]);

  function style(row, index) {
    const [id, label] = defaults.get(row.config_group) || [4 + index, row.config_group];
    const subject = row.subject_name || row.subject_id;
    return {
      color: palette[id % palette.length],
      dash: ['', '8 4', '3 4', '10 4 2 4'][id % 4],
      label: label ? subject + ' · ' + label : subject,
    };
  }

  function highlight(wrap, selected) {
    wrap.querySelectorAll('.trend-series, .legend-item').forEach(el => {
      el.classList.toggle('is-muted', !!selected && el.dataset.series !== selected);
    });
  }

  function legend(wrap, series, hidden, render, esc) {
    const legend = wrap.querySelector('#chart-legend');
    legend.innerHTML = series.map(({name, color, label, dash, value}) =>
      '<button type="button" class="legend-item" aria-pressed="' + !hidden[name] + '" data-series="' + esc(name) + '" title="' + esc(name) + '">' +
      '<svg width="30" height="12" aria-hidden="true"><path d="M1 6H29" stroke="' + color +
      '" stroke-width="2.6" stroke-dasharray="' + dash + '"/></svg>' +
      '<span>' + esc(label) + '</span><strong>' + esc(value) + '</strong></button>'
    ).join('');
    legend.querySelectorAll('button').forEach((el, index) => {
      const name = el.dataset.series;
      el.onmouseenter = el.onfocus = () => highlight(wrap, hidden[name] ? null : name);
      el.onmouseleave = el.onblur = () => highlight(wrap, null);
      el.onclick = event => {
        hidden[name] = !hidden[name];
        render();
        if (event.detail === 0) legend.children[index]?.focus();
      };
    });
  }

  function endLabels(labels, width, top, bottom, right, esc) {
    // Place the text independently from the real y values. Leaders stay attached to data.
    const gap = 26;
    labels.sort((a, b) => a.y - b.y);
    let cursor = top;
    for (const point of labels) {
      point.textY = Math.max(cursor, point.y);
      cursor = point.textY + gap;
    }
    cursor = bottom;
    for (let i = labels.length - 1; i >= 0; i--) {
      labels[i].textY = Math.min(cursor, labels[i].textY);
      cursor = labels[i].textY - gap;
    }
    const textX = width - right + 28;
    return labels.map(({name, label, color, x, y, textY, value}) => {
      const full = label + '  ' + value;
      const caption = width < 680 ? value : full;
      return '<g class="trend-series trend-end-label" data-series="' + esc(name) + '">' +
        '<title>' + esc(name) + '</title>' +
        '<path d="M' + (x + 6) + ' ' + y + ' L' + (textX - 10) + ' ' + textY +
        '" fill="none" stroke="' + color + '" stroke-width="1.4" opacity=".75"/>' +
        '<text x="' + textX + '" y="' + (textY + 4) + '" fill="var(--ink)" font-weight="600">' + esc(caption) + '</text></g>';
    }).join('');
  }

  function bar(row, width, style, ratio, attrs, esc) {
    const y = row * 60 + 22;
    const track = width - 16;
    return '<g class="trend-bar" ' + attrs + '>' +
      '<title>' + esc(style.name) + '</title>' +
      '<rect x="0" y="' + (y - 19) + '" width="' + width + '" height="48" fill="transparent"/>' +
      '<text x="8" y="' + y + '" fill="var(--ink)">' + esc(style.label) + '</text>' +
      '<text x="' + (width - 8) + '" y="' + y + '" text-anchor="end" fill="var(--ink)">' + esc(style.value) + '</text>' +
      '<rect x="8" y="' + (y + 10) + '" width="' + track + '" height="10" rx="5" fill="var(--line)"/>' +
      '<rect x="8" y="' + (y + 10) + '" width="' + track * Math.min(1, Math.max(0, ratio)) +
      '" height="10" rx="5" fill="' + style.color + '"/></g>';
  }

  function fitLabel(el, max, suffix = '') {
    if (el.getComputedTextLength() <= max) return;
    const name = el.textContent.slice(0, el.textContent.length - suffix.length);
    let low = 0, high = name.length;
    while (low < high) {
      const mid = Math.ceil((low + high) / 2);
      el.textContent = name.slice(0, mid) + '…' + suffix;
      if (el.getComputedTextLength() <= max) low = mid;
      else high = mid - 1;
    }
    el.textContent = name.slice(0, low) + '…' + suffix;
  }

  function bindChart(wrap, right) {
    const svg = wrap.querySelector('svg.trend-svg');
    svg.querySelectorAll('.trend-end-label text').forEach(el => {
      const split = el.textContent.lastIndexOf('  ');
      if (split >= 0) fitLabel(el, right - 30, el.textContent.slice(split));
    });
    svg.querySelectorAll('.trend-bar').forEach(group => {
      const [name, value] = group.querySelectorAll('text');
      fitLabel(name, svg.viewBox.baseVal.width - 28 - value.getComputedTextLength());
    });
    svg.querySelectorAll('.trend-series').forEach(el => {
      el.onmouseenter = () => highlight(wrap, el.dataset.series);
      el.onmouseleave = () => highlight(wrap, null);
    });
  }

  function changes(items, esc) {
    const box = document.getElementById('trend-changes');
    box.hidden = items.length === 0;
    box.querySelector('summary').textContent = '变更记录（' + items.length + '）';
    items.sort((a, b) => b.date.localeCompare(a.date));
    box.querySelector('ul').innerHTML = items.map(item =>
      '<li><time>' + esc(item.date) + '</time><strong>' + esc(item.name) + '</strong><span>' +
      esc(item.tags.join(' · ')) + '</span></li>'
    ).join('');
  }
  function compareAt(svg, point, esc) {
    const peers = Array.from(svg.querySelectorAll('[data-metric-val]')).filter(other =>
      other !== point && other.dataset.period === point.dataset.period);
    if (!peers.length) return '';
    return '<div class="peer-heading">同期其他配置</div>' + peers.map(other =>
      '<div class="pop-row"><span>' + esc(other.dataset.label) + '</span><strong>' +
        esc(other.dataset.metricVal) + '</strong></div>').join('');
  }

  return {style, legend, bar, endLabels, bindChart, changes, compareAt};
})();
