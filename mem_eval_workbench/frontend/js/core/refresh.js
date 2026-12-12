// Reconcile trusted renderer output without unmounting focused controls or scroll containers.
export function refreshMarkup(root, html) {
  const next = document.createElement("template");
  next.innerHTML = html;
  reconcile(root, next.content);
}

function reconcile(parent, next) {
  for (const [i, child] of Array.from(next.childNodes).entries()) {
    const current = parent.childNodes[i];
    if (!current) { parent.append(child.cloneNode(true)); continue; }
    if (current.isEqualNode(child)) continue;
    if (current.nodeName !== child.nodeName || current.id !== child.id) {
      current.replaceWith(child.cloneNode(true));
      continue;
    }
    if (child.nodeType !== Node.ELEMENT_NODE) {
      current.nodeValue = child.nodeValue;
      continue;
    }
    const keep = name => name === "open" && current.tagName === "DETAILS";
    for (const name of current.getAttributeNames()) {
      if (!keep(name) && !child.hasAttribute(name)) current.removeAttribute(name);
    }
    for (const attr of child.attributes) {
      if (!keep(attr.name) && current.getAttribute(attr.name) !== attr.value) {
        current.setAttribute(attr.name, attr.value);
      }
    }
    reconcile(current, child);
  }
  while (parent.childNodes.length > next.childNodes.length) parent.lastChild.remove();
}
