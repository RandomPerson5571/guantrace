import assert from "node:assert/strict";
import { createServer } from "vite";
const server = await createServer({ configFile: "vite.config.js", logLevel: "error", server: { middlewareMode: true, hmr: false, ws: false }, appType: "custom" });
try {
  const { driveLabSensorSummary, parseEkfReading, parseInnovation, consistency, chiSquareQuantile } = await server.ssrLoadModule("/ekf/diagnostics.ts");
  const { parseDescriptor } = await server.ssrLoadModule("/brain/signalDescriptor.ts");
  const { ViewingFeature } = await server.ssrLoadModule("/viewing/ViewingFeature.ts");
  assert.deepEqual(parseEkfReading("GT1,98,52,device.distance.18.distance_mm,0"), {
    timeMs: 98, sequence: 52, topic: "device.distance.18.distance_mm", value: 0,
  });
  assert.equal(parseEkfReading("GT1,4294967296,1,device.rotation.2.position_deg,15"), null);
  const row = parseInnovation("GTE1,100,1,8,0,2,4,0,1,2,3,4,5,6");
  const summary = driveLabSensorSummary([
    "GT1,98,52,device.rotation.3.position_deg,0",
    "GT1,99,53,ekf.distance.15.valid,0",
  ].map(line => ({ reading: parseEkfReading(line) })), [row]);
  assert.deepEqual(summary.map(sensor => sensor.port), [3, 19, 18, 15, 1, 17]);
  assert.equal(summary[0].reading.value, 0);
  assert.equal(summary[0].updates, null);
  assert.equal(summary[1].updates, 1);
  assert.equal(summary[2].reading, undefined);
  assert.equal(summary[3].updates, 0);
  assert.equal(summary[3].lastFusion, "Skipped");
  const { readCapture, captureResults } = await server.ssrLoadModule("/ekf/capture.ts");
  const podLine = "GTE2,75,1,10,42,0.003,0.000009,1,0,0,0,0,0,0";
  const pod = captureResults(await readCapture(new File([podLine], "pod.gt")));
  assert.equal(pod.results[0].measurement, "Odom pod vs distance · port 18 (m)");
  assert.ok(Math.abs(pod.results[0].statistics.meanNis - 1) < 1e-12);
  assert.deepEqual(pod.innovations[0].gain, []);
  const wire = Array.from({ length: 6201 }, (_, i) => `GTE2,${i},1,${i},0,2,4,1,1,2,3,0,0,0`);
  wire.push("GTE2,6300,1,6203,19,2,4,1,1,2,3,0,0,0", "GTE2,invalid",
    "GT1,6301,55,ekf.heading_sigma_rad,0.4", "GTD1,6301,ekf.slipping,estimator,0,boolean,bool,100",
    "[START],6400", "GTE2,6400,2,0,0,2,4,0,1,2,3,0,0,0");
  const input = [...wire, "GT1,7000,42,input.controller.left_x,12"].join("\r\n");
  const capture = await readCapture(new File([input], "capture.gt"));
  assert.deepEqual(capture, wire);
  const saved = captureResults(capture);
  const exported = JSON.stringify({ ...saved, records: capture });
  assert.deepEqual(await readCapture(new File([exported], "EKF.json")), wire);
  await assert.rejects(readCapture(new File(["{}"], "EKF.json")), /records array/);
  assert.equal(saved.innovations.length, 6203);
  assert.equal(saved.results[0].statistics.count, 6201);
  assert.deepEqual(saved.results.map(r => [r.run, r.epoch, r.source]), [[0,1,0], [0,1,19], [1,2,0]]);
  assert.equal(saved.missing, 2);
  assert.equal(saved.invalidRecords[0].line, "GTE2,invalid");
  assert.equal(saved.sensorReadings[0].topic, "ekf.heading_sigma_rad");
  assert.equal(saved.descriptors[0].topic, "ekf.slipping");
  const poseOnly = parseInnovation("GTE2,100,1,8,17,2,4,1,1,2,3,1.25,-0.04,0.001");
  assert.deepEqual(poseOnly.gain, [1, 2, 3]);
  assert.deepEqual(poseOnly.pose, { x_m: 1.25, y_m: -0.04, heading_rad: 0.001 });
  assert.equal(row.pose, undefined);
  const extended = "GTE1,100,1,8,17,2,4,1,1,2,3,4,5,6";
  const posed = parseInnovation(extended + ",1.25,-0.04,0.001");
  assert.deepEqual(posed.pose, { x_m: 1.25, y_m: -0.04, heading_rad: 0.001 });
  assert.deepEqual(posed.gain, row.gain);
  for (const suffix of [",1,2", ",1,2,NaN", ",1,2,3,4"]) assert.equal(parseInnovation(extended + suffix), null);
  assert.equal(row.gain.length, 6);
  assert.equal(row.accepted, false);
  assert.equal(consistency([row]).meanNis, 1);
  assert.equal(consistency([row]).rejected, 1);
  for (const line of ["GTE1,100,1,8,0,2,0,0,1,2,3,4,5,6", "GTE1,100,1,8,0,2,4,2,1,2,3,4,5,6", "GTE1,100,1,8,99,2,4,0,1,2,3,4,5,6", "GTE1,100,1,8,0,2,4,0,1,2,3,4,5,", "GTE1,100,1,8,0,NaN,4,0,1,2,3,4,5,6"]) assert.equal(parseInnovation(line), null, line);
  // Published chi-square reference quantiles; includes large-N average bounds.
  for (const [p, df, expected] of [[.025, 1, .000982069117175], [.975, 1, 5.023886187315], [.025, 2, .05063561596858], [.975, 2, 7.377758908228], [.975, 100, 129.5611971858]]) {
    assert.ok(Math.abs(chiSquareQuantile(p, df) - expected) < 1e-7);
  }
  const constant = consistency(Array.from({ length: 100 }, (_, i) => ({ ...row, sequence: i })));
  assert.equal(constant.acf[0].y, null); // zero variance is undefined, not white
  assert.ok(constant.averageLower < 1 && constant.averageUpper > 1);
  const alternating = consistency(Array.from({ length: 100 }, (_, i) => ({ ...row, residual: i % 2 ? -2 : 2 })));
  assert.ok(alternating.acf[0].y < -.98);
  // A delayed correction crosses the uint32 rollover in reverse arrival order.
  const delayed = captureResults([[4294967290, 1], [4, 4], [4294967295, 2]].map(
    ([stamp, residual], i) => `GTE2,${stamp},1,${i},17,${residual},1,1,-0.5,0,0,0,0,0`));
  assert.deepEqual(delayed.innovations.map(v => v.time), [4294967290, 4294967300, 4294967295]);
  assert.ok(Math.abs(delayed.results[0].statistics.acf[0].y + 1/42) < 1e-12);
  const tiny = consistency([1, 2, 4].map(v => ({ ...row, residual: v * 1e-12 })));
  assert.ok(Math.abs(tiny.acf[0].y + 1/42) < 1e-12);
  assert.equal(alternating.meanResidual, 0);
  assert.equal(alternating.coverage, 1);
  assert.equal(consistency([]), null);
  assert.equal(parseDescriptor("GTD1,0,input.controller.left_x,controller,0,counts,int32,100").period, 100);
  assert.equal(parseDescriptor("GTD1,0,device.motor.1.rpm,motor,1,rpm,float64,100").unit, "rpm");
  assert.equal(parseDescriptor("GTD1,0,<script>,motor,1,rpm,float64,100"), null);
  assert.equal(parseDescriptor("GTD1,0,a,motor,99,rpm,float64,100"), null);
  const view = new ViewingFeature();
  view.load({ poses: [{ t: 0, x: 1, y: 2, theta: 0 }], watches: [{ t: 0, id: 1, label: "x", value: 1 }], logs: [{ t: 0, message: "keep" }] });
  assert.equal(view.data.watches.length, 1);
  const poses = view.data.poses.length, logs = view.data.logs.length;
  view.clearWatches();
  assert.equal(view.data.watches.length, 0);
  assert.equal(view.projection.watchMarkers.length, 0);
  assert.equal(view.data.poses.length, poses);
  assert.equal(view.data.logs.length, logs);
  view.appendLiveBatch({ watches: [{ t: 1, id: 1, label: "x", value: 2 }] });
  assert.equal(view.data.watches.length, 1);
  assert.equal(view.projection.watchMarkers.length, 1);
  console.log("EKF statistics, descriptor validation, and watch clearing regressions passed.");
} finally { await server.close(); }
