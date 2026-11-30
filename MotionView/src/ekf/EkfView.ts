import { captureResults, isCaptureRecord, readCapture } from "./capture";
import { bindPlotWindow } from "../charts/plotWindow";
import { chartFont, inspectSamples, sampleTooltip } from "../charts/inspect";
import { exportMotionViewJson, isTauriRuntime } from "../tauri/commands";
import Chart from "chart.js/auto";
import type { ChartDataset } from "chart.js";
import { requiredElement } from "../dom/elements";
import { subscribeMode } from "../app/modeController";
import type { LiveEvents } from "../live/LiveEvents";
import { driveLabSensorSummary, consistency, parseEkfReading, parseInnovation, sourceName, type Innovation } from "./diagnostics";

type Point = { x: number; y: number | null };
const fmt = (n: number) => Number(n.toPrecision(4)).toString();
export class EkfView {
  #rows: Innovation[] = [];
  #records: string[] = [];
  #sensorReadings: { reading: NonNullable<ReturnType<typeof parseEkfReading>> }[] = [];
  #paused = false;
  #streaming = false;
  #missed = 0;
  #invalid = 0;
  #last: Innovation | null = null;
  #timer: number | null = null;
  #visible = false;
  #chart: Chart<"line", Point[]> | null = null;
  readonly #source = requiredElement("ekfSource", HTMLSelectElement);
  readonly #kind = requiredElement("ekfKind", HTMLSelectElement);
  readonly #status = requiredElement("ekfStatus", HTMLElement);
  readonly #sensors = requiredElement("ekfSensors", HTMLTableSectionElement);
  readonly #metrics = requiredElement("ekfMetrics", HTMLElement);
  readonly #advice = requiredElement("ekfAdvice", HTMLElement);
  readonly #panel = requiredElement("ekfPanel", HTMLElement);
  constructor(live: LiveEvents) {
    bindPlotWindow("ekf", [this.#source, this.#kind]);
    const pause = requiredElement("ekfPause", HTMLButtonElement);
    pause.onclick = () => {
      this.#paused = !this.#paused;
      pause.textContent = this.#paused ? "Resume" : "Pause";
      pause.setAttribute("aria-pressed", String(this.#paused));
      if (!this.#paused) this.render();
    };
    requiredElement("ekfClear", HTMLButtonElement).onclick = () => { this.clear(); this.render(); };
    const file = requiredElement("ekfFile", HTMLInputElement);
    const importButton = requiredElement("ekfImport", HTMLButtonElement);
    importButton.onclick = () => file.click();
    file.onchange = async () => {
      const selected = file.files?.[0]; file.value = "";
      if (!selected) return;
      if (this.#streaming) { this.#status.textContent = "Stop the robot stream before importing an EKF log."; return; }
      try {
        const lines = await readCapture(selected);
        if (this.#streaming) throw new Error("Stop the robot stream before importing an EKF log.");
        if (!lines.some(line => parseEkfReading(line) || (/^GTE[12],/.test(line) && parseInnovation(line)))) throw new Error("No valid EKF records in this file.");
        this.clear(); this.#records = lines; lines.forEach(line => this.receiveRecord(line)); this.render();
      } catch (error) { this.#status.textContent = (error as Error).message; }
    };
    const saveStatus = requiredElement("ekfSaveStatus", HTMLElement);
    requiredElement("ekfSaveResults", HTMLButtonElement).onclick = async () => {
      if (!this.#records.length) {
        saveStatus.textContent = "No readings to save.";
        return;
      }
      const savedAt = new Date().toISOString();
      const filenameBase = `EKF ${savedAt.replace(/[:.]/g, "-")}`;
      try {
        const jsonContents = JSON.stringify({ savedAt, ...captureResults(this.#records), records: this.#records });
        if (isTauriRuntime()) {
          const file = await exportMotionViewJson({ filenameBase, location: "downloads", customPath: null, jsonContents });
          saveStatus.textContent = `Saved to ${file.path}`;
        } else {
          const url = URL.createObjectURL(new Blob([jsonContents], { type: "application/json" }));
          const link = document.createElement("a");
          link.href = url; link.download = filenameBase + ".json"; link.click();
          window.setTimeout(() => URL.revokeObjectURL(url), 1000);
          saveStatus.textContent = `Download requested for ${link.download}`;
        }
      } catch (error) {
        saveStatus.textContent = `Could not save results: ${(error as Error)?.message ?? String(error)}`;
      }
    };
    requiredElement("ekfExport", HTMLButtonElement).onclick = () => {
      const url = URL.createObjectURL(new Blob([this.#records.join("\n") + "\n"], { type: "text/plain" }));
      const link = document.createElement("a"); link.href = url; link.download = "ekf.gt1"; link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
    this.#source.onchange = this.#kind.onchange = () => this.render();
    subscribeMode(mode => {
      this.#visible = mode === "ekf";
      this.#panel.hidden = !this.#visible;
      this.render();
    });
    live.streamChanged.subscribe(({ current }) => {
      this.#streaming = current !== "idle";
      importButton.disabled = this.#streaming;
      importButton.title = this.#streaming ? "Stop the robot stream before importing" : "";
      if (current === "starting") { this.clear(); this.render(); }
    });
    live.diagnosticRecord.subscribe(line => {
      if (!isCaptureRecord(line)) return;
      this.#records.push(line);
      if (!this.receiveRecord(line)) return;
      if (this.#timer === null) this.#timer = window.setTimeout(() => {
        this.#timer = null;
        if (!this.#paused) this.render();
      }, 250);
    });
  }
  private receiveRecord(line: string): boolean {
    if (line.startsWith("[START],")) { this.clearView(); return true; }
    if (!/^GTE[12],/.test(line)) {
      const reading = parseEkfReading(line);
      if (reading) {
        this.#sensorReadings.push({ reading });
        if (this.#sensorReadings.length > 6000) this.#sensorReadings.shift();
      }
      return reading !== null;
    }
    this.receive(line);
    return true;
  }
  private clear(): void {
    this.#records = [];
    this.clearView();
  }
  private clearView(): void {
    this.#sensorReadings = [];
    this.#rows = []; this.#last = null; this.#missed = 0; this.#invalid = 0;
  }
  private receive(line: string): void {
    const row = parseInnovation(line);
    if (!row) { this.#invalid++; return; }
    const last = this.#last;
    if (last && row.epoch !== last.epoch) this.clearView();
    else if (last) {
      const delta = (row.sequence - last.sequence) >>> 0;
      if (!delta || delta > 0x7fffffff) return;
      this.#missed += delta - 1;
      row.time = last.time + ((row.time - (last.time >>> 0)) | 0);
    }
    this.#last = row;
    this.#rows.push(row);
    if (this.#rows.length > 6000) this.#rows.shift();
  }
  private render(): void {
    if (!this.#visible) return;
    const sensors = driveLabSensorSummary(this.#sensorReadings, this.#rows);
    this.#sensors.replaceChildren(...sensors.map(sensor => {
      const tr = document.createElement("tr");
      const latest = sensor.reading ? `${fmt(sensor.reading.value)} ${sensor.unit} · ${sensor.reading.timeMs / 1000} s` : "No sample";
      for (const value of [sensor.name, String(sensor.port), latest, sensor.updates === null ? "Prediction input" : String(sensor.updates),
        sensor.unit === "mm" ? sensor.lastFusion ?? "No report" : "—"]) tr.insertCell().textContent = value;
      return tr;
    }));
    const sources = [...new Set(this.#rows.map(row => row.source))].sort((a, b) => a - b);
    const selected = this.#source.value;
    this.#source.replaceChildren(...sources.map(source => new Option(sourceName(source), String(source))));
    if (selected !== "" && sources.includes(Number(selected))) this.#source.value = selected;
    const rows = this.#rows.filter(row => row.source === Number(this.#source.value)).slice(-1200)
      .sort((a, b) => a.time - b.time);
    this.#status.textContent = `${this.#paused ? "Paused view · " : ""}${rows.length} selected updates · ${this.#rows.length} retained across all sensors · ${this.#missed} missing updates across all sensors · ${this.#invalid} invalid records. Latest reset only.`;
    const podComparison = Number(this.#source.value) >= 25;
    const gainOption = this.#kind.querySelector<HTMLOptionElement>('option[value="gain"]');
    if (gainOption) gainOption.disabled = podComparison;
    if (podComparison && this.#kind.value === "gain") this.#kind.value = "innovation";
    const stats = consistency(rows);
    this.#metrics.textContent = stats ?
      `Mean innovation ${fmt(stats.meanResidual)} · Mean NIS ${fmt(stats.meanNis)} (expected 1; 95% average bounds ${fmt(stats.averageLower)}–${fmt(stats.averageUpper)}) · NIS coverage ${fmt(stats.coverage * 100)}% (expected 95%) · Within ±3σ ${fmt(stats.threeSigma * 100)}% (expected 99.7%) · ${stats.rejected} rejected` : "No measurements yet.";
    this.#advice.textContent = !stats ? "" : [
      stats.meanNis > stats.averageUpper ? "High NIS: check model bias and underestimated Q or R." :
        stats.meanNis < stats.averageLower ? "Low NIS: check inflated Q or R." : "Mean NIS is inside the reference bounds.",
      Math.abs(stats.meanNormalized) > 1.96 / Math.sqrt(stats.count) ? "Innovation mean differs from zero; inspect sensor bias and the motion model." : "",
      "ACF should be near zero at nonzero lags. Correlation can indicate unmodeled dynamics or low Q. Bounds are approximate when samples are correlated or missing. Q/R cannot be identified from NIS alone.",
    ].filter(Boolean).join(" ");
    this.#chart ??= new Chart(requiredElement("ekfCanvas", HTMLCanvasElement), {
      plugins: [inspectSamples],
      type: "line", data: { datasets: [] }, options: {
        font: chartFont,
        animation: false, parsing: false, maintainAspectRatio: false,
        interaction: { mode: "index", axis: "x", intersect: false },
        scales: { x: { type: "linear", ticks: { color: "#b9c4d0" }, title: { display: true, color: "#b9c4d0" } }, y: { ticks: { color: "#b9c4d0" }, title: { display: true, color: "#b9c4d0" } } },
        plugins: { tooltip: sampleTooltip, legend: { labels: { color: "#b9c4d0" } } },
      },
    });
    const series: ChartDataset<"line", Point[]>[] = [];
    const add = (label: string, data: Point[], color: string, dashed = false) => series.push({
      label, data, borderColor: color, backgroundColor: color, borderWidth: 1.5,
      borderDash: dashed ? [5, 4] : [], pointRadius: rows.length === 1 ? 3 : 0,
    });
    const time = (f: (row: Innovation) => number | null) => rows.map(row => ({ x: row.time / 1000, y: f(row) }));
    if (stats) {
      if (this.#kind.value === "acf") {
        add("Normalized innovation ACF", stats.acf, "#8bb8ff");
        for (const sign of [-1, 1]) add(`${sign > 0 ? "+" : "−"}95% reference`, stats.acf.map(p => ({ x: p.x, y: sign * stats.acfBound })), "#ffbf7b", true);
      } else if (this.#kind.value === "gain") {
        ["x", "y", "heading", "velocity", "yaw rate", "gyro bias"].slice(0, Math.max(...rows.map(row => row.gain.length))).forEach((name, i) =>
          add(`K · ${name} (state SI / measurement SI)`, time(row => row.gain[i] ?? null), ["#8bb8ff", "#ffbf7b", "#8cdbb0", "#d3a4ff", "#ff8090", "#dbd97d"][i]));
      } else if (this.#kind.value === "nis") {
        add("NIS", time(row => row.residual ** 2 / row.variance), "#8bb8ff");
        add("2.5% χ²(1)", time(() => stats.lower), "#ffbf7b", true);
        add("97.5% χ²(1)", time(() => stats.upper), "#ffbf7b", true);
      } else {
        add("Innovation", time(row => row.residual), "#8bb8ff");
        for (const sign of [-1, 1]) add(`${sign > 0 ? "+" : "−"}3√S`, time(row => sign * 3 * Math.sqrt(row.variance)), "#ffbf7b", true);
        series.push({ label: "Rejected", data: time(row => row.accepted ? null : row.residual), showLine: false, pointRadius: 4, pointStyle: "crossRot", borderColor: "#ff8090" });
      }
    }
    this.#chart.data.datasets = series;
    this.#chart.options.scales!.x!.title = { display: true, color: "#b9c4d0", text: this.#kind.value === "acf" ? "Measurement lag (samples)" : "Robot time (s)" };
    this.#chart.update("none");
  }
}
