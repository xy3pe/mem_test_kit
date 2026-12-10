// Pointer drag/drop, pan, zoom wheel, and keyboard controls for Plugin Canvas.
import { canvasBlankTap, canvasNodeDrop, flowCardHeight, flowCardWidth, flowDragThreshold } from "./canvas-layout.js";
import { implLabel } from "./canvas-inspector.js";

const clamp = (v, low, high) => Math.min(high, Math.max(low, v));

export function bindCanvasInteractions(ctx) {
  const {
    panel, port, libraryPanel, nodes, readonly,
    getState, setDrag, setSuppressClick,
    pos, draw, scale, select, install, dismissOrphans, saveView, feedback,
  } = ctx;

  let drag = null;
  let dragFrame = 0;

  function nodeDrop(id, e) {
    const { assembly } = getState();
    return canvasNodeDrop(id, document.elementFromPoint(e.clientX, e.clientY), port, libraryPanel, assembly.orphans);
  }

  function draggedPosition(d, e) {
    const { zoom } = getState();
    return {
      x: clamp(d.origin.x + (e.clientX - d.x + port.scrollLeft - d.left) / zoom, 0, 9000),
      y: clamp(d.origin.y + (e.clientY - d.y + port.scrollTop - d.top) / zoom, 0, 9000),
    };
  }

  port.addEventListener(
    "wheel",
    (e) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      const { zoom } = getState();
      scale(zoom * Math.exp(-clamp(e.deltaY, -140, 140) * 0.008), e.clientX, e.clientY);
    },
    { passive: false },
  );

  panel.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (panel.classList.contains("flow-wide")) panel.querySelector('[data-action="wide"]')?.click();
      else select(null);
    }
    const node = e.target.closest("[data-node]");
    const step = { ArrowLeft: [-12, 0], ArrowRight: [12, 0], ArrowUp: [0, -12], ArrowDown: [0, 12] }[e.key];
    if (!readonly && node && step && e.altKey) {
      e.preventDefault();
      const id = node.dataset.node;
      const p = pos(id);
      const { positions } = getState();
      positions[id] = { x: clamp(p.x + step[0], 0, 9000), y: clamp(p.y + step[1], 0, 9000) };
      draw();
      saveView();
    }
  });

  panel.addEventListener("pointerdown", (e) => {
    if (drag || e.button !== 0 || !e.isPrimary) return;
    const item = e.target.closest("[data-unit], [data-node]");
    if (readonly && item) return;
    if (!item && !port.contains(e.target)) return;
    if (!item && e.target === port && (e.offsetX >= port.clientWidth || e.offsetY >= port.clientHeight)) return;
    const id = item?.dataset.node;
    drag = {
      pointer: e.pointerId,
      capture: item || port,
      unit: item?.dataset.unit,
      impl: item?.dataset.impl,
      id,
      x: e.clientX,
      y: e.clientY,
      left: port.scrollLeft,
      top: port.scrollTop,
      origin: id && pos(id),
      moved: false,
    };
    setDrag(drag);
    drag.capture.setPointerCapture(e.pointerId);
  });

  panel.addEventListener("pointermove", (e) => {
    if (!drag || drag.pointer !== e.pointerId) return;
    const dx = e.clientX - drag.x;
    const dy = e.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < flowDragThreshold) return;
    drag.moved = true;
    if (drag.unit) {
      port.classList.add("accept-drop");
      if (!drag.ghost) {
        drag.ghost = document.createElement("div");
        drag.ghost.className = "flow-ghost";
        drag.ghost.textContent = [nodes.get(drag.unit).label, implLabel(drag.impl)].filter(Boolean).join(" · ");
        panel.append(drag.ghost);
      }
      drag.ghost.style.left = e.clientX + 12 + "px";
      drag.ghost.style.top = e.clientY + 12 + "px";
    } else if (drag.id) {
      const { assembly } = getState();
      if (assembly.orphans.includes(drag.id)) {
        libraryPanel.classList.add("can-return");
        libraryPanel.classList.toggle("return-hover", nodeDrop(drag.id, e) === "dismiss");
      }
      drag.preview = draggedPosition(drag, e);
      if (!dragFrame) {
        dragFrame = requestAnimationFrame(() => {
          dragFrame = 0;
          draw();
        });
      }
    } else {
      port.scrollTo(drag.left - dx, drag.top - dy);
    }
  });

  function finish(e) {
    if (!drag || drag.pointer !== e.pointerId) return;
    const d = drag;
    drag = null;
    setDrag(null);
    if (dragFrame) {
      cancelAnimationFrame(dragFrame);
      dragFrame = 0;
    }
    d.ghost?.remove();
    port.classList.remove("accept-drop");
    libraryPanel.classList.remove("can-return", "return-hover");
    const st = getState();
    if (canvasBlankTap(d, e) && (st.selected || st.defaultMode !== "overview")) {
      st.setDefaultMode("overview");
      select(null);
    }
    if (!d.moved) return;
    setSuppressClick(true);
    setTimeout(() => setSuppressClick(false), 0);
    if (e.type !== "pointerup") {
      if (d.id) draw();
      return;
    }
    if (d.id) {
      const destination = nodeDrop(d.id, e);
      if (destination === "dismiss") {
        dismissOrphans([d.id]);
        return;
      }
      if (destination === "place") {
        st.positions[d.id] = draggedPosition(d, e);
        saveView();
      }
      draw();
      return;
    }
    if (d.unit) {
      const r = port.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) return;
      const hit = document.elementFromPoint(e.clientX, e.clientY)?.closest("[data-node]");
      if (hit && hit.dataset.node !== d.unit) {
        feedback("此位置属于" + nodes.get(hit.dataset.node).label + "。请拖到画布空白处或同类节点。");
        return;
      }
      const { zoom } = getState();
      const point = hit
        ? pos(d.unit)
        : {
            x: clamp((e.clientX - r.left + port.scrollLeft) / zoom - flowCardWidth / 2, 0, 9000),
            y: clamp((e.clientY - r.top + port.scrollTop) / zoom - flowCardHeight / 2, 0, 9000),
          };
      install(d.unit, d.impl, point);
    }
  }

  panel.addEventListener("pointerup", finish);
  panel.addEventListener("pointercancel", finish);
  panel.addEventListener("lostpointercapture", finish);
}
