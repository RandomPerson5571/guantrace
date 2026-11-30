import type { Chart, Plugin, TooltipItem, LinearScaleOptions } from "chart.js";

const number = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 6 });

export const chartFont = { family: 'system-ui, -apple-system, "Segoe UI", sans-serif', size: 13 };

export const sampleTooltip = {
  backgroundColor: "#101b29",
  borderColor: "#526477",
  borderWidth: 1,
  padding: 10,
  callbacks: {
    title: (items: TooltipItem<"line">[]) => {
      const first = items[0];
      if (!first || first.parsed.x === null) return "";
      const axis = (first.chart.scales.x.options as LinearScaleOptions).title.text;
      return `${axis} · ${number.format(first.parsed.x)}`;
    },
    label: (item: TooltipItem<"line">) => ` ${item.dataset.label}  ${item.parsed.y === null ? "—" : number.format(item.parsed.y)}`,
  },
};

const cleanup = new WeakMap<Chart<"line">, () => void>();

export const inspectSamples: Plugin<"line"> = {
  id: "inspect-samples",
  afterInit(chart) {
    const canvas = chart.canvas;
    canvas.tabIndex = 0;
    canvas.style.cursor = "crosshair";
    canvas.title = "Hover to inspect. Use the left and right arrow keys to step through samples.";
    canvas.setAttribute("aria-keyshortcuts", "ArrowLeft ArrowRight Escape");
    const output = document.createElement("span");
    output.setAttribute("role", "status");
    output.style.cssText = "position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)";
    canvas.after(output);
    function clear() {
      chart.setActiveElements([]);
      chart.tooltip?.setActiveElements([], { x: 0, y: 0 });
      output.textContent = "";
      chart.draw();
    }
    function step(event: KeyboardEvent) {
      if (event.key === "Escape") return clear();
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      const active = chart.tooltip?.getActiveElements()[0];
      const meta = chart.getSortedVisibleDatasetMetas().find(m => m.index === active?.datasetIndex)
        ?? chart.getSortedVisibleDatasetMetas()[0];
      if (!meta?.data.length) return;
      event.preventDefault();
      const direction = event.key === "ArrowRight" ? 1 : -1;
      let index = active?.datasetIndex === meta.index ? active.index + direction
        : direction > 0 ? 0 : meta.data.length - 1;
      while (index >= 0 && index < meta.data.length) {
        const element = meta.data[index];
        if (!("skip" in element && element.skip)) {
          const selected = [{ datasetIndex: meta.index, index }];
          chart.setActiveElements(selected);
          chart.tooltip?.setActiveElements(selected, element);
          chart.draw();
          output.textContent = [chart.tooltip?.title.join(" "), chart.tooltip?.body[0]?.lines.join(" ")].join(" ");
          break;
        }
        index += direction;
      }
    }
    canvas.addEventListener("keydown", step);
    canvas.addEventListener("blur", clear);
    cleanup.set(chart, () => {
      canvas.removeEventListener("keydown", step);
      canvas.removeEventListener("blur", clear);
      output.remove();
    });
  },
  afterDestroy(chart) {
    cleanup.get(chart)?.();
    cleanup.delete(chart);
  },
  afterDatasetsDraw(chart) {
    const active = chart.tooltip?.getActiveElements();
    if (!active?.length) return;
    const { left, right, top, bottom } = chart.chartArea;
    const { x, y } = active[0].element;
    if (x < left || x > right || y < top || y > bottom) return;
    const ctx = chart.ctx;
    ctx.save();
    ctx.strokeStyle = "#a6b9cd";
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(x, top);
    ctx.lineTo(x, bottom);
    if (active.length === 1) {
      ctx.moveTo(left, y);
      ctx.lineTo(right, y);
    }
    ctx.stroke();
    ctx.restore();
  },
};
