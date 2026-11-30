import Chart from "chart.js/auto";
import type { ChartDataset, LinearScaleOptions } from "chart.js";
import { invokeCommand, isTauriRuntime } from "../tauri/commands";

export interface PlotSnapshot {
  title: string;
  detail: string;
  datasets: ChartDataset<"line", { x: number; y: number | null }[]>[];
  x: string;
  y: string;
  mode: "nearest" | "index";
  axis: "x" | "xy";
}

export function bindPlotWindow(prefix: "sysid" | "ekf", selectors: HTMLSelectElement[]) {
  const button = document.getElementById(prefix + "Popout") as HTMLButtonElement;
  const status = document.getElementById(prefix + "WindowStatus")!;
  button.onclick = async () => {
    status.textContent = "";
    const chart = Chart.getChart(prefix + "Canvas");
    if (!chart?.data.datasets.length) {
      status.textContent = "Load graph data before opening a window.";
      return;
    }
    const labels = selectors.map(select => select.selectedOptions[0]?.text ?? "");
    const title = (prefix === "ekf" ? "EKF" : "SysId") + " · " + labels.pop();
    const snapshot: PlotSnapshot = {
      title, detail: labels.filter(Boolean).join(" · "),
      datasets: chart.data.datasets.filter((_, i) => chart.isDatasetVisible(i)) as PlotSnapshot["datasets"],
      x: String((chart.scales.x.options as LinearScaleOptions).title.text ?? ""),
      y: String((chart.scales.y.options as LinearScaleOptions).title.text ?? ""),
      mode: prefix === "ekf" ? "index" : "nearest",
      axis: chart.options.interaction?.axis === "xy" ? "xy" : "x",
    };
    const id = crypto.randomUUID();
    const channel = new BroadcastChannel("plot-" + id);
    const timeout = window.setTimeout(() => {
      channel.close();
      status.textContent = "The graph window did not receive the plot. Try opening it again.";
    }, 30000);
    try {
      const data = structuredClone(snapshot);
      channel.onmessage = ({ data: message }) => {
        if (message === "ready") {
          channel.postMessage(data);
          clearTimeout(timeout);
          channel.close();
        }
      };
      if (isTauriRuntime()) {
        await invokeCommand("open_analysis_graph", { id, title });
      } else if (!window.open("analysis-graph.html#" + id, "_blank", "popup,width=900,height=620")) {
        throw new Error("Popup blocked");
      }
    } catch {
      clearTimeout(timeout);
      channel.close();
      status.textContent = "Couldn’t open the graph. Check window permissions and try again.";
    }
  };
}
