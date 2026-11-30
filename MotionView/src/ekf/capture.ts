import { consistency, isEkfTopic, parseEkfReading, parseInnovation, sourceName, type Innovation } from "./diagnostics";
import { parseDescriptor } from "../brain/signalDescriptor";

export function isCaptureRecord(line: string) {
  if (/^(?:GTE[12],|\[START\],)/.test(line)) return true;
  const fields = line.split(",", 4);
  return (fields[0] === "GT1" && isEkfTopic(fields[3])) ||
    (fields[0] === "GTD1" && isEkfTopic(fields[2]));
}

// Retain wire order independently of validation, plot windows and epoch resets.
export function captureResults(lines: readonly string[]) {
  const innovations: Innovation[] = [];
  const sensorReadings: NonNullable<ReturnType<typeof parseEkfReading>>[] = [];
  const descriptors: NonNullable<ReturnType<typeof parseDescriptor>>[] = [];
  const invalidRecords: { index: number; line: string }[] = [];
  const results: { run: number; epoch: number; source: number; measurement: string; statistics: ReturnType<typeof consistency> }[] = [];
  let run = 0, missing = 0, last: Innovation | undefined;
  const groups = new Map<number, Innovation[]>();
  function finishEpoch() {
    for (const [source, rows] of groups) {
      results.push({ run, epoch: rows[0].epoch, source, measurement: sourceName(source), statistics: consistency(rows.sort((a, b) => a.time - b.time)) });
    }
    groups.clear();
    last = undefined;
  }
  for (const [index, line] of lines.entries()) {
    if (line.startsWith("[START],")) { finishEpoch(); run++; continue; }
    if (line.startsWith("GT1,")) {
      const sample = parseEkfReading(line);
      if (sample) { sensorReadings.push(sample); continue; }
    } else if (line.startsWith("GTD1,")) {
      const descriptor = parseDescriptor(line);
      if (descriptor) { descriptors.push(descriptor); continue; }
    } else {
      const row = parseInnovation(line);
      if (row) {
        innovations.push(row);
        if (last && row.epoch !== last.epoch) finishEpoch();
        if (last) {
          const delta = (row.sequence - last.sequence) >>> 0;
          if (!delta || delta > 0x7fffffff) continue;
          missing += delta - 1;
          row.time = last.time + ((row.time - (last.time >>> 0)) | 0);
        }
        last = row;
        if (!groups.has(row.source)) groups.set(row.source, []);
        groups.get(row.source)!.push(row);
        continue;
      }
    }
    invalidRecords.push({ index, line });
  }
  finishEpoch();
  return { innovations, sensorReadings, descriptors, results, missing, invalid: invalidRecords.length, invalidRecords,
    poseAndImuReadings: sensorReadings.filter(row => row.topic.startsWith("pose.") || row.topic.startsWith("device.imu.")) };
}

export async function readCapture(file: Blob & { name?: string }): Promise<string[]> {
  if (file.name?.toLowerCase().endsWith(".json") || file.type === "application/json") {
    const capture = JSON.parse(await file.text());
    if (!Array.isArray(capture?.records) || !capture.records.every((line: unknown) => typeof line === "string")) {
      throw new Error("Expected an EKF results JSON file with a records array of log lines.");
    }
    return capture.records.filter(isCaptureRecord);
  }
  const reader = file.stream().pipeThrough(new TextDecoderStream()).getReader();
  const records: string[] = [];
  let remainder = "";
  function append(line: string) {
    if (line.endsWith("\r")) line = line.slice(0, -1);
    if (isCaptureRecord(line)) records.push(line);
  }
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      const lines = (remainder + value).split("\n");
      remainder = lines.pop()!;
      lines.forEach(append);
    }
    append(remainder);
  } finally { reader.releaseLock(); }
  return records;
}
