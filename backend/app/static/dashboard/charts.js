"use strict";

// Reusable SVG bars / line chart. A null point is a gap, not a zero.
class DashboardChart {
  constructor(frame) {
    this.frame = frame;
    this.svg = frame.querySelector("svg");
    this.tooltip = frame.querySelector(".chart-tooltip");
    this.tipTitle = this.tooltip.querySelector("strong");
    this.tipValue = this.tooltip.querySelector("span");
    this.empty = frame.querySelector(".chart-empty");
    this.announcement = frame.querySelector(".chart-announcement");
    this.reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
    this.index = null;
    this.options = null;
    this.layout = null;
    this.observer = new ResizeObserver(([entry]) => {
      const {width, height} = entry.contentRect;
      if (width !== this.width || height !== this.height) this.draw();
    });
    this.observer.observe(frame);
    this.svg.addEventListener("pointermove", (event) => {
      if (event.pointerType !== "touch") this.selectAt(event);
    });
    this.svg.addEventListener("pointerleave", (event) => {
      if (event.pointerType !== "touch") this.select(null);
    });
    this.svg.addEventListener("pointerup", (event) => {
      if (event.pointerType === "touch") this.selectAt(event, true);
    });
    frame.addEventListener("keydown", (event) => {
      if (!this.layout) return;
      const last = this.options.points.length - 1;
      let index = this.index ?? last;
      if (event.key === "ArrowLeft") index--;
      else if (event.key === "ArrowRight") index++;
      else if (event.key === "Home") index = 0;
      else if (event.key === "End") index = last;
      else if (event.key === "Escape") { this.select(null); return; }
      else return;
      event.preventDefault();
      this.select(Math.max(0, Math.min(last, index)), true);
    });
    frame.addEventListener("blur", () => this.select(null));
  }

  destroy() { this.observer.disconnect(); }

  static svgNode(tag, attrs = {}, text = "") {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (text) node.textContent = text;
    return node;
  }

  set(options) {
    const signature = JSON.stringify([options.kind, options.mode, options.points]);
    if (signature === this.signature) return;
    const animate = this.options?.mode !== options.mode || !this.layout;
    if (this.options?.mode !== options.mode) this.index = null;
    const period = this.options?.points[this.index]?.label;
    this.options = options;
    if (period) {
      const next = options.points.findIndex((point) => point.label === period);
      this.index = next >= 0 ? next : null;
    }
    this.signature = signature;
    this.draw(animate);
  }

  draw(animate = false) {
    if (!this.options) return;
    const {points, kind, format, empty, floor = 0} = this.options;
    const values = points.map((point) => point.value).filter(Number.isFinite);
    this.empty.textContent = empty;
    this.empty.hidden = values.length > 0;
    this.frame.tabIndex = values.length ? 0 : -1;
    const {width, height} = this.frame.getBoundingClientRect();
    this.width = width;
    this.height = height;
    if (!width || !height || !values.length) {
      this.svg.replaceChildren();
      this.layout = null;
      this.select(null);
      return;
    }
    const node = DashboardChart.svgNode;
    const plot = node("g", {class: "chart-series"});
    const grid = node("g", {class: "chart-grid"});
    const selection = node("g", {class: "chart-selection", visibility: "hidden"});
    const cursor = node("line", {class: "chart-crosshair"});
    const marker = node("circle", {class: "chart-marker", r: 5});
    selection.append(cursor, marker);
    const dataMin = Math.min(...values), dataMax = Math.max(...values);
    const rawRange = kind === "line" ? Math.max(1, dataMax - dataMin) : Math.max(1, dataMax - Math.min(0, dataMin));
    const magnitude = 10 ** Math.floor(Math.log10(rawRange / 4));
    const step = Math.max(1, ([1, 2, 2.5, 5, 10].find((v) => v * magnitude >= rawRange / 4) ?? 10) * magnitude);
    const low = kind === "line" ? Math.max(0, Math.floor(dataMin / step) * step - step) : Math.floor(Math.min(0, dataMin) / step) * step;
    const high = Math.max(low + step, Math.ceil(Math.max(dataMax, floor) / step) * step + (kind === "line" ? step : 0));
    const axis = new Intl.NumberFormat("ru-RU", {notation: "compact", maximumFractionDigits: 1});
    const left = Math.max(32, Math.max(axis.format(low).length, axis.format(high).length) * 7 + 12);
    const right = width - 12, top = 12, bottom = height - 27;
    const slot = (right - left) / points.length;
    const x = (i) => left + slot * (i + .5);
    const y = (value) => bottom - (bottom - top) * (value - low) / (high - low);
    this.svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    const ticks = Math.min(5, Math.round((high - low) / step));
    const gridValues = Array.from({length: ticks + 1}, (_, i) => Math.round(low + (high - low) * i / ticks));
    if (low < 0 && !gridValues.includes(0)) gridValues.push(0);
    for (const value of gridValues) {
      const py = y(value);
      grid.append(node("line", {x1: left, x2: right, y1: py, y2: py, class: value === 0 ? "chart-zero" : ""}));
      grid.append(node("text", {x: left - 8, y: py + 4, "text-anchor": "end"}, axis.format(value)));
    }
    const labelCount = Math.min(points.length, width < 400 ? 4 : 6);
    const labels = new Set(Array.from({length: labelCount}, (_, i) => Math.round(i * (points.length - 1) / Math.max(1, labelCount - 1))));
    for (const index of labels) {
      const px = Math.max(left + 16, Math.min(right - 16, x(index)));
      grid.append(node("text", {x: px, y: height - 6, "text-anchor": "middle"}, points[index].tick));
    }
    const id = `${this.frame.id}-fill`;
    const defs = node("defs");
    const gradient = node("linearGradient", {id, x1: "0%", x2: "0%", y1: "0%", y2: "100%"});
    gradient.append(node("stop", {offset: "0%", class: "chart-stop-start"}), node("stop", {offset: "100%", class: "chart-stop-end"}));
    defs.append(gradient);
    if (kind === "line") {
      let segment = [];
      const appendSegment = () => {
        if (!segment.length) return;
        const line = segment.map(([px, py], i) => `${i ? "L" : "M"}${px} ${py}`).join(" ");
        if (segment.length > 1) {
          const area = `${line} L${segment.at(-1)[0]} ${bottom} L${segment[0][0]} ${bottom} Z`;
          plot.append(node("path", {d: area, fill: `url(#${id})`, class: "chart-area"}));
          plot.append(node("path", {d: line, class: "chart-line"}));
        }
        plot.append(...segment.map(([px, py]) => node("circle", {cx: px, cy: py, r: 2.6, class: "chart-point"})));
        segment = [];
      };
      points.forEach(({value}, i) => {
        if (Number.isFinite(value)) segment.push([x(i), y(value)]);
        else appendSegment();
      });
      appendSegment();
    } else {
      const barWidth = Math.min(30, Math.max(1, slot * .68));
      const base = y(0);
      points.forEach(({value}, i) => {
        if (!Number.isFinite(value)) return;
        const negative = value < 0;
        plot.append(node("rect", {
          x: x(i) - barWidth / 2, y: value > 0 ? y(value) : value === 0 ? base - 2 : base,
          width: barWidth, height: Math.max(2, Math.abs(y(value) - base)), rx: Math.min(4, barWidth / 2),
          fill: negative ? "var(--chart-negative)" : `url(#${id})`, class: "chart-bar",
        }));
      });
    }
    this.svg.replaceChildren(defs, grid, plot, selection);
    this.layout = {left, right, top, bottom, slot, x, y, cursor, marker, selection, format};
    this.select(this.index);
    if (animate && !this.reducedMotion.matches && typeof plot.animate === "function") {
      plot.animate([{opacity: 0, transform: "translateY(5px)"}, {opacity: 1, transform: "none"}],
        {duration: 360, easing: "cubic-bezier(.2,.7,.3,1)"});
    }
  }

  selectAt(event, announce = false) {
    if (!this.layout) return;
    const offset = event.clientX - this.svg.getBoundingClientRect().left;
    const {left, right, slot} = this.layout;
    this.select(offset >= left && offset < right ? Math.floor((offset - left) / slot) : null, announce);
  }

  select(index, announce = false) {
    const point = index == null ? null : this.options?.points[index];
    this.index = point ? index : null;
    this.tooltip.hidden = !point || !this.layout;
    if (!this.layout) return;
    const {top, bottom, x, y, selection, cursor, marker, format} = this.layout;
    selection.setAttribute("visibility", point ? "visible" : "hidden");
    if (!point) return;
    const value = Number.isFinite(point.value);
    const px = x(index), py = value ? y(point.value) : bottom;
    for (const [key, number] of Object.entries({x1: px, x2: px, y1: top, y2: bottom})) cursor.setAttribute(key, number);
    marker.setAttribute("cx", px);
    marker.setAttribute("cy", py);
    marker.setAttribute("visibility", value ? "visible" : "hidden");
    this.tipTitle.textContent = point.label;
    this.tipValue.textContent = value ? format(point.value) : "Нет данных";
    const pw = this.tooltip.offsetWidth, ph = this.tooltip.offsetHeight;
    this.tooltip.style.left = `${Math.max(2, Math.min(this.frame.clientWidth - pw - 2, px - pw / 2))}px`;
    this.tooltip.style.top = `${Math.max(2, Math.min(bottom - ph, py - ph - 10 >= 0 ? py - ph - 10 : py + 10))}px`;
    if (announce) this.announcement.textContent = `${point.label}: ${this.tipValue.textContent}`;
  }
}
