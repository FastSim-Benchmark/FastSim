const DEFAULT_HISTORY_LIMIT = 600;
const CHART_COLORS = Object.freeze(["#4ca5e8", "#ef8d62", "#72c79c", "#c59add"]);

function finiteNumber(value) {
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : null;
}

function timestampSeconds(value) {
  const numeric = finiteNumber(value);
  if (numeric !== null) return numeric;
  if (typeof value !== "string") return null;
  const milliseconds = Date.parse(value);
  return Number.isFinite(milliseconds) ? milliseconds / 1000 : null;
}

export class BoundedTimeSeries {
  constructor(limit = DEFAULT_HISTORY_LIMIT) {
    if (!Number.isSafeInteger(limit) || limit < 2 || limit > 10_000) {
      throw new RangeError("time-series limit must be an integer between 2 and 10000");
    }
    this.limit = limit;
    this.samples = [];
  }

  append(sample) {
    const time = finiteNumber(sample?.time);
    const value = finiteNumber(sample?.value);
    if (time === null || value === null) return false;
    const previous = this.samples.at(-1);
    if (previous && time < previous.time) return false;
    const normalized = Object.freeze({ time, value, breakBefore: sample?.breakBefore === true });
    if (previous && time === previous.time) this.samples[this.samples.length - 1] = normalized;
    else this.samples.push(normalized);
    if (this.samples.length > this.limit) this.samples.splice(0, this.samples.length - this.limit);
    return true;
  }

  clear() { this.samples.length = 0; }

  values() { return this.samples; }
}

export function jointCurveOptions(targets = []) {
  const options = [];
  const identities = new Set();
  for (const [targetIndex, target] of targets.entries()) {
    const spaces = Array.isArray(target?.command_spaces) ? target.command_spaces : [];
    for (const [spaceIndex, space] of spaces.entries()) {
      if (!String(space?.command_space_id ?? "").startsWith("joint.position")) continue;
      const axes = Array.isArray(space?.axes) ? space.axes : [];
      for (const [axisIndex, axis] of axes.entries()) {
        if (typeof axis?.name !== "string" || !axis.name) continue;
        const identity = `${target?.entity_id ?? ""}\u0000${target?.resource_group ?? ""}\u0000${axis.name}`;
        if (identities.has(identity)) continue;
        identities.add(identity);
        const unit = Array.isArray(axis.units) && typeof axis.units[0] === "string" ? axis.units[0] : "";
        options.push(Object.freeze({
          key: JSON.stringify([targetIndex, spaceIndex, axisIndex]),
          targetIndex,
          spaceIndex,
          axisIndex,
          entityId: String(target?.entity_id ?? ""),
          resourceGroup: String(target?.resource_group ?? ""),
          commandSpace: String(space.command_space_id),
          axis: axis.name,
          unit,
          label: `${target?.entity_id ?? "unknown"} / ${target?.resource_group ?? "default"} / ${axis.name}`,
        }));
      }
    }
  }
  return Object.freeze(options);
}

export function normalizeProcessMetrics(payload) {
  if (!payload || payload.schema !== "fastsim-process-metrics/1") {
    throw new Error("process metrics must use schema fastsim-process-metrics/1");
  }
  const sampledAt = timestampSeconds(payload.sampled_at);
  const pid = Number(payload.pid);
  const cpuPercent = finiteNumber(payload.cpu_percent);
  const rssBytes = finiteNumber(payload.rss_bytes);
  const gpuMemoryBytes = payload.gpu_memory_bytes === null ? null : finiteNumber(payload.gpu_memory_bytes);
  if (sampledAt === null || !Number.isSafeInteger(pid) || pid <= 0 || cpuPercent === null || cpuPercent < 0 || rssBytes === null || rssBytes < 0) {
    throw new Error("process metrics contain invalid required values");
  }
  if (gpuMemoryBytes !== null && gpuMemoryBytes < 0) throw new Error("process metrics contain invalid GPU memory");
  return Object.freeze({
    sampledAt,
    pid,
    cpuPercent,
    rssBytes,
    gpuMemoryBytes,
    gpuMemoryAvailable: payload.gpu_memory_available === true,
    gpuMemoryUnavailableReason: typeof payload.gpu_memory_unavailable_reason === "string"
      ? payload.gpu_memory_unavailable_reason
      : null,
  });
}

export function chartDomain(series) {
  const samples = series.flatMap((entry) => entry.samples ?? []);
  if (!samples.length) return null;
  let xMin = Math.min(...samples.map((sample) => sample.time));
  let xMax = Math.max(...samples.map((sample) => sample.time));
  let yMin = Math.min(...samples.map((sample) => sample.value));
  let yMax = Math.max(...samples.map((sample) => sample.value));
  if (xMin === xMax) { xMin -= 0.5; xMax += 0.5; }
  if (yMin === yMax) {
    const padding = Math.max(Math.abs(yMin) * 0.1, 0.5);
    yMin -= padding;
    yMax += padding;
  } else {
    const padding = (yMax - yMin) * 0.08;
    yMin -= padding;
    yMax += padding;
  }
  return Object.freeze({ xMin, xMax, yMin, yMax });
}

function canvasSize(canvas) {
  const rect = canvas.getBoundingClientRect();
  const ratio = Math.max(1, Math.min(2, globalThis.devicePixelRatio || 1));
  const width = Math.max(240, Math.round(rect.width * ratio));
  const height = Math.max(130, Math.round(rect.height * ratio));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  return { width, height, ratio };
}

export function drawTimeSeriesChart(canvas, {
  series = [],
  xLabel = "Time (s)",
  yLabel = "Value",
  colors = CHART_COLORS,
} = {}) {
  const context = canvas?.getContext?.("2d");
  if (!context) return false;
  const { width, height, ratio } = canvasSize(canvas);
  context.clearRect(0, 0, width, height);
  context.fillStyle = "#111519";
  context.fillRect(0, 0, width, height);
  const domain = chartDomain(series);
  if (!domain) return false;

  const margin = { left: 58 * ratio, right: 18 * ratio, top: 16 * ratio, bottom: 34 * ratio };
  const plotWidth = Math.max(1, width - margin.left - margin.right);
  const plotHeight = Math.max(1, height - margin.top - margin.bottom);
  const x = (value) => margin.left + (value - domain.xMin) / (domain.xMax - domain.xMin) * plotWidth;
  const y = (value) => margin.top + (domain.yMax - value) / (domain.yMax - domain.yMin) * plotHeight;

  context.lineWidth = ratio;
  context.strokeStyle = "#2a3239";
  context.fillStyle = "#7e8992";
  context.font = `${10 * ratio}px DejaVu Sans Mono, Consolas, monospace`;
  context.textAlign = "right";
  context.textBaseline = "middle";
  for (let index = 0; index <= 4; index += 1) {
    const fraction = index / 4;
    const py = margin.top + fraction * plotHeight;
    const value = domain.yMax - fraction * (domain.yMax - domain.yMin);
    context.beginPath();
    context.moveTo(margin.left, py);
    context.lineTo(width - margin.right, py);
    context.stroke();
    context.fillText(value.toFixed(2), margin.left - 7 * ratio, py);
  }
  context.textAlign = "center";
  context.textBaseline = "top";
  for (let index = 0; index <= 4; index += 1) {
    const fraction = index / 4;
    const px = margin.left + fraction * plotWidth;
    const value = domain.xMin + fraction * (domain.xMax - domain.xMin);
    context.fillText(value.toFixed(1), px, height - margin.bottom + 7 * ratio);
  }

  for (const [index, entry] of series.entries()) {
    if (!entry.samples?.length) continue;
    context.beginPath();
    context.lineWidth = 1.8 * ratio;
    context.strokeStyle = entry.color ?? colors[index % colors.length];
    entry.samples.forEach((sample, sampleIndex) => {
      const px = x(sample.time);
      const py = y(sample.value);
      if (sampleIndex === 0 || sample.breakBefore === true) context.moveTo(px, py);
      else context.lineTo(px, py);
    });
    context.stroke();
  }

  context.fillStyle = "#929ca5";
  context.font = `${10 * ratio}px Noto Sans CJK SC, Segoe UI, Arial, sans-serif`;
  context.textAlign = "center";
  context.textBaseline = "bottom";
  context.fillText(xLabel, margin.left + plotWidth / 2, height - 2 * ratio);
  context.save();
  context.translate(12 * ratio, margin.top + plotHeight / 2);
  context.rotate(-Math.PI / 2);
  context.fillText(yLabel, 0, 0);
  context.restore();
  return true;
}
