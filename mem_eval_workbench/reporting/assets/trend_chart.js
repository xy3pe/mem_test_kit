// Small, shared SVG helpers for the self-contained trend dashboard.
const trendChart = (() => {
  const palette = ['--accent', '--trend-teal', '--trend-slate', '--trend-plum', '--trend-ochre', '--trend-olive', '--ink-2'];
  const markers = [
    'M-4.5 0a4.5 4.5 0 1 0 9 0a4.5 4.5 0 1 0 -9 0',
    'M0 -5.5L5.5 0 0 5.5 -5.5 0Z',
    'M-4 -4H4V4H-4Z',
    'M0 -5.5L5 4H-5Z',
  ];
  const defaults = new Map([
    ['baseline_top50', [0, '基线 Top 50']],
    ['infer_false_keyword_top50', [1, '关闭推理 · 关键词 Top 50']],
    ['resurface_default_top50', [2, 'Top 50']],
    ['mnemotree_default_top50', [3, 'Top 50']],
  ]);

  function style(row, index) {
    const [id, label] = defaults.get(row.config_group) || [defaults.size + index, row.config_group];
    const subject = row.subject_name || row.subject_id;
    return {
      color: 'var(' + palette[id % palette.length] + ')',
      shape: markers[id % markers.length],
      label: label ? subject + ' · ' + label : subject,
    };
  }

  function marker({color, shape}, x, y, attrs = '') {
    return '<path transform="translate(' + x + ' ' + y + ')" d="' + shape + '" fill="' + color +
      '" stroke="var(--surface)" stroke-width="1.5" stroke-linejoin="round" ' + attrs + '/>';
  }

  function icon(style, line = false) {
    const stem = line ? '<path d="M1 7H25" stroke="' + style.color + '" stroke-width="2.2" stroke-linecap="round"/>' : '';
    return '<svg width="' + (line ? 26 : 14) + '" height="14" aria-hidden="true">' +
      stem + marker(style, line ? 13 : 7, 7) + '</svg>';
  }

  function highlight(wrap, selected) {
    wrap.querySelectorAll('.trend-series, .legend-item').forEach(el => {
      el.classList.toggle('is-muted', !!selected && el.dataset.series !== selected);
    });
  }

  function legend(wrap, series, hidden, render, esc) {
    const legend = wrap.querySelector('#chart-legend');
    legend.innerHTML = series.map(({name, color, label, shape, value}) =>
      '<button type="button" class="legend-item" aria-pressed="' + !hidden[name] + '" data-series="' + esc(name) + '" title="' + esc(name) + '">' +
      icon({color, shape}, true) +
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
      marker(style, 13, y - 4) +
      '<text x="26" y="' + y + '" fill="var(--ink)">' + esc(style.label) + '</text>' +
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
      fitLabel(name, svg.viewBox.baseVal.width - 46 - value.getComputedTextLength());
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

  return {style, marker, icon, legend, bar, endLabels, bindChart, changes, compareAt};
})();
