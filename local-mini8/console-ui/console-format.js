const escapeHTML = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (ch) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        ch
      ],
  );

const opt = (val, txt, selected) =>
  `<option value="${escapeHTML(val)}"${val === selected ? " selected" : ""}>${escapeHTML(txt)}</option>`;
