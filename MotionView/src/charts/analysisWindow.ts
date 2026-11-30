import Chart from "chart.js/auto";
import { getCurrentWebviewWindow } from "@tauri-apps/api/webviewWindow";
import { isTauriRuntime } from "../tauri/commands";
import type { PlotSnapshot } from "./plotWindow";
import { chartFont, inspectSamples, sampleTooltip } from "./inspect";
import "../styles/base.css";
import "../sysid/sysid.css";

const id = isTauriRuntime() ? getCurrentWebviewWindow().label.slice("analysis-".length) : location.hash.slice(1);
const channel = new BroadcastChannel("plot-" + id);
channel.onmessage = ({ data }: MessageEvent<PlotSnapshot>) => {
  channel.close();
  document.title = data.title;
  document.getElementById("title")!.textContent = data.title;
  document.getElementById("detail")!.textContent = [data.detail, "Snapshot"].filter(Boolean).join(" · ");
  const canvas = document.querySelector("canvas")!;
  canvas.setAttribute("aria-label", data.title);
  new Chart(canvas, {
    type: "line", data: { datasets: data.datasets }, plugins: [inspectSamples],
    options: {
      font: chartFont,
      responsive: true, maintainAspectRatio: false, animation: false, parsing: false,
      interaction: { mode: data.mode, axis: data.axis, intersect: false },
      plugins: { tooltip: sampleTooltip, legend: { labels: { color: "#d9e2ed", boxWidth: 12 } } },
      scales: {
        x: { type: "linear", ticks: { color: "#b9c4d0" }, title: { display: !!data.x, text: data.x, color: "#b9c4d0" } },
        y: { ticks: { color: "#b9c4d0" }, title: { display: !!data.y, text: data.y, color: "#b9c4d0" } },
      },
    },
  });
};
channel.postMessage("ready");
