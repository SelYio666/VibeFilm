// Offline desk: the clock belongs to A. Audio files are rendered by the host,
// already trimmed and padded to this window. No network fetch or HTML injection.
const tracks = data.tracks,
  regions = new Map(),
  markedTracks = new Map();
const seconds = (q) => {
  const [n, d = 1] = q.split("/").map(Number);
  return n / d;
};
const origin = seconds(frames[0].time_q),
  span = seconds(frames.at(-1).end_q) - origin;
const times = frames.map((f) => seconds(f.time_q) - origin);
let time = times[idx],
  current = 0,
  context,
  ready,
  sources = [],
  gains = [],
  startClock = 0,
  raf = 0,
  preparing = false;
let playing = false,
  request = 0,
  drag = null,
  paintId = 0;
const bound = (v, min = 0, max = 1) => Math.max(min, Math.min(max, v));
const activeKeys = () => [...new Set([...notes.keys(), ...regions.keys()])].sort((a, b) => a - b);
function trackMark() {
  const frame = frames[idx].frame;
  if (notes.has(frame) || regions.has(frame)) {
    if (tracks.length) markedTracks.set(frame, tracks[current].id);
  } else markedTracks.delete(frame);
  dirty = true;
  updateNotes();
}
function annotations() {
  return activeKeys().map((frame) => ({
    frame,
    text: notes.get(frame) || "",
    region: regions.get(frame),
    track: markedTracks.get(frame),
  }));
}
function deskLabels() {
  put("heat", t("显示差异", "Heatmap"));
  put("box", t("框选问题", "Mark region"));
  put("clearBox", t("清除框选", "Clear box"));
  put("loopLabel", t("循环", "Loop"));
  put("restart", t("从头播放", "From start"));
  put("audioTitle", t("同步试听", "Audio tracks"));
  put("drawHelp", t("在 A 画面上拖出矩形，松开保存。", "Drag a rectangle on A. Release to save."));
  put(
    "sparseHint",
    t(
      "抽帧预览：声音连续，画面停在上一张已选帧。",
      "Sparse preview: audio continues while the last sampled frame is held.",
    ),
  );
  updatePlay();
}
function updatePlay() {
  put("play", preparing ? "…" : playing ? t("暂停", "Pause") : t("播放", "Play"));
}
function updatePosition() {
  $("needle").style.left = 100 * bound(time / span) + "%";
  put("elapsed", `${time.toFixed(3)} / ${span.toFixed(3)} s`);
}
function seekFrame() {
  stop();
  time = times[idx];
  updatePosition();
}
function stop() {
  request++;
  preparing = false;
  if (playing) time = bound(context.currentTime - startClock, 0, span);
  playing = false;
  cancelAnimationFrame(raf);
  for (const source of sources) {
    source.stop();
    source.disconnect();
  }
  for (const gain of gains) gain.disconnect();
  sources = [];
  gains = [];
  updatePlay();
  updatePosition();
}
function follow(value) {
  time = bound(value, 0, span);
  const i = times.findLastIndex((v) => v <= time);
  if (i !== idx) {
    idx = i;
    render();
  }
  updatePosition();
}
function tick() {
  if (!playing) return;
  const at = Math.max(0, context.currentTime - startClock);
  if (at >= span) {
    stop();
    follow(span);
    if ($("loop").checked) {
      follow(0);
      play();
    }
    return;
  }
  follow(at);
  raf = requestAnimationFrame(tick);
}
// Parse only the PCM16 WAVs written by our own exporter. Preserve native rates;
// Web Audio mixes sources on a single context clock, including while switching.
function samples(t) {
  const raw = atob(data.clips[t.file]);
  const n = t.samples * t.channels;
  if (raw.length !== 44 + 2 * n || raw.slice(36, 40) !== "data") throw Error("PCM");
  const a = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const k = 44 + 2 * i;
    let v = raw.charCodeAt(k) + 256 * raw.charCodeAt(k + 1);
    a[i] = (v >= 32768 ? v - 65536 : v) / 32768;
  }
  return a;
}
const pcm = tracks.map(samples);
function wave() {
  if (!tracks.length) return;
  const c = $("wave"),
    ctx = c.getContext("2d"),
    width = (c.width = 1000),
    mid = c.height / 2;
  const a = pcm[current];
  ctx.fillStyle = "#323e49";
  ctx.fillRect(0, mid, width, 1);
  ctx.fillStyle = "#9bd9c2";
  for (let x = 0; x < width; x += 3) {
    let peak = 0;
    for (
      let i = Math.floor((x * a.length) / width);
      i < Math.min(a.length, Math.ceil(((x + 3) * a.length) / width));
      i++
    )
      peak = Math.max(peak, Math.abs(a[i]));
    const h = Math.max(0.6, Math.sqrt(peak) * (mid - 1));
    ctx.fillRect(x, mid - h, 2, 2 * h);
  }
}
async function play() {
  if (playing || preparing) {
    stop();
    follow(time);
    return;
  }
  const token = ++request;
  preparing = true;
  updatePlay();
  put("playError", "");
  try {
    context ??= new AudioContext();
    await context.resume();
    if (request !== token) return;
    if (time >= span - 0.000001) follow(0);
    ready ??= tracks.map((t, j) => {
      const buf = context.createBuffer(t.channels, t.samples, t.rate);
      for (let ch = 0; ch < t.channels; ch++) {
        const out = buf.getChannelData(ch);
        for (let i = 0; i < t.samples; i++) out[i] = pcm[j][i * t.channels + ch];
      }
      return buf;
    });
    const start = context.currentTime + 0.025;
    for (const [i, buf] of ready.entries()) {
      const src = context.createBufferSource(),
        gain = context.createGain();
      src.buffer = buf;
      gain.gain.value = i === current ? 1 : 0;
      src.connect(gain).connect(context.destination);
      sources.push(src);
      gains.push(gain);
      src.start(start, time, Math.max(0.00001, span - time));
    }
    startClock = start - time;
    playing = true;
    preparing = false;
    updatePlay();
    tick();
  } catch (err) {
    if (request === token) {
      stop();
      put("playError", t("声音无法播放，请用桌面浏览器打开。", "Audio unavailable. Try a desktop browser."));
    }
  }
}
function selectTrack(i) {
  current = i;
  for (const [j, b] of [...$("tracks").children].entries()) b.setAttribute("aria-pressed", j === i);
  if (playing)
    for (const [j, g] of gains.entries()) g.gain.setValueAtTime(j === i ? 1 : 0, context.currentTime);
  wave();
}
function setupAudio() {
  $("sound").hidden = !tracks.length;
  if (!tracks.length) return;
  $("sparseHint").hidden = data.options.step === 1;
  for (const [i, t] of tracks.entries()) {
    const button = document.createElement("button");
    button.textContent = t.label;
    button.onclick = () => selectTrack(i);
    $("tracks").append(button);
  }
  $("play").onclick = play;
  $("restart").onclick = () => {
    stop();
    follow(0);
    play();
  };
  $("wave").onclick = (e) => {
    const rect = $("wave").getBoundingClientRect(),
      resume = playing;
    stop();
    follow(bound((e.clientX - rect.left) / rect.width) * span);
    if (resume) play();
  };
  $("jump").onfocus = $("memo").onfocus = () => {
    if (playing || preparing) {
      stop();
      follow(time);
    }
  };
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && playing) stop();
  });
  selectTrack(0);
  updatePosition();
}
function fit() {
  const img = $("ia");
  if (!img.naturalWidth || !img.clientWidth || !img.clientHeight) return;
  const scale = Math.min(img.clientWidth / img.naturalWidth, img.clientHeight / img.naturalHeight);
  const w = img.naturalWidth * scale,
    h = img.naturalHeight * scale;
  Object.assign($("surface").style, {
    width: w + "px",
    height: h + "px",
    left: img.offsetLeft + (img.clientWidth - w) / 2 + "px",
    top: img.offsetTop + (img.clientHeight - h) / 2 + "px",
  });
}
function displayBox(box) {
  const marker = $("rect");
  marker.hidden = !box;
  if (box)
    Object.assign(marker.style, {
      left: box.x0 * 100 + "%",
      top: box.y0 * 100 + "%",
      width: (box.x1 - box.x0) * 100 + "%",
      height: (box.y1 - box.y0) * 100 + "%",
    });
}
function drawMode(enabled) {
  if (enabled) {
    stop();
    if ($("mode").value === "b") {
      $("mode").value = "a";
      render();
    }
  }
  $("surface").classList.toggle("drawing", enabled);
  $("box").setAttribute("aria-pressed", enabled);
  $("drawHelp").hidden = !enabled;
  if (!enabled) {
    drag = null;
    displayBox(regions.get(frames[idx].frame));
  }
  fit();
}
function markRegion() {
  const canvas = $("surface");
  function pos(e) {
    const r = canvas.getBoundingClientRect();
    return [bound((e.clientX - r.left) / r.width), bound((e.clientY - r.top) / r.height)];
  }
  function area(e) {
    const [x, y] = pos(e);
    return {
      x0: Math.min(x, drag.x),
      x1: Math.max(x, drag.x),
      y0: Math.min(y, drag.y),
      y1: Math.max(y, drag.y),
    };
  }
  canvas.onpointerdown = (e) => {
    if (!canvas.classList.contains("drawing") || e.button !== 0 || drag) return;
    stop();
    const [x, y] = pos(e);
    drag = { x, y, id: e.pointerId, frame: frames[idx].frame };
    canvas.setPointerCapture(e.pointerId);
  };
  canvas.onpointermove = (e) => {
    if (drag?.id === e.pointerId) displayBox(area(e));
  };
  canvas.onpointercancel = () => drawMode(false);
  canvas.onpointerup = (e) => {
    if (drag?.id !== e.pointerId) return;
    const box = area(e);
    if (
      drag.frame === frames[idx].frame &&
      (box.x1 - box.x0) * canvas.clientWidth >= 3 &&
      (box.y1 - box.y0) * canvas.clientHeight >= 3
    ) {
      regions.set(drag.frame, box);
      trackMark();
    }
    drawMode(false);
    refreshOverlay();
  };
  $("box").onclick = () => drawMode(!canvas.classList.contains("drawing"));
  $("clearBox").onclick = () => {
    regions.delete(frames[idx].frame);
    drawMode(false);
    trackMark();
    refreshOverlay();
  };
  $("heat").hidden = !data.reference;
  $("heat").disabled = !data.comparable;
  $("heat").onclick = () => {
    const on = $("heat").getAttribute("aria-pressed") !== "true";
    $("heat").setAttribute("aria-pressed", on);
    if (on && $("mode").value === "b") {
      $("mode").value = "both";
      render();
    } else refreshOverlay();
  };
  new ResizeObserver(fit).observe($("ia"));
  $("ia").onload = fit;
}
// Use a single overlay matching the visible A pixels (not the figure's black bars).
async function refreshOverlay() {
  const key = ++paintId,
    f = frames[idx],
    box = regions.get(f.frame);
  fit();
  displayBox(box);
  $("clearBox").hidden = !box;
  $("delta").hidden = true;
  put("score", "");
  if (data.reference && !data.comparable) {
    put("score", t("尺寸不一致，需先对齐", "Geometry differs; align first"));
    return;
  }
  if (!data.comparable || $("heat").getAttribute("aria-pressed") !== "true" || $("mode").value === "b")
    return;
  const a = $("ia"),
    b = $("ib");
  try {
    await Promise.all([a.decode(), b.decode()]);
  } catch {
    return;
  }
  if (key !== paintId) return;
  const c = $("delta"),
    w = (c.width = a.naturalWidth),
    h = (c.height = a.naturalHeight);
  if (w !== b.naturalWidth || h !== b.naturalHeight) return;
  const ctx = c.getContext("2d", { willReadFrequently: true });
  ctx.drawImage(a, 0, 0);
  const out = ctx.getImageData(0, 0, w, h),
    x = out.data;
  ctx.drawImage(b, 0, 0);
  const y = ctx.getImageData(0, 0, w, h).data;
  let changed = 0;
  const left = box ? Math.floor(box.x0 * w) : 0,
    right = box ? Math.ceil(box.x1 * w) : w,
    top = box ? Math.floor(box.y0 * h) : 0,
    bottom = box ? Math.ceil(box.y1 * h) : h;
  for (let j = 0; j < h; j++)
    for (let i = 0; i < w; i++) {
      const p = (j * w + i) * 4,
        d = Math.max(Math.abs(x[p] - y[p]), Math.abs(x[p + 1] - y[p + 1]), Math.abs(x[p + 2] - y[p + 2]));
      if (d >= 24 && i >= left && i < right && j >= top && j < bottom) changed++;
      x[p] = 255;
      x[p + 1] = Math.max(40, 225 - d);
      x[p + 2] = 44;
      x[p + 3] = d < 24 ? 0 : Math.min(245, 130 + d);
    }
  ctx.putImageData(out, 0, 0);
  c.hidden = false;
  put(
    "score",
    (box ? t("框内", "ROI") : t("全帧", "Frame")) +
      " Δ ≥ 24 · " +
      ((100 * changed) / ((right - left) * (bottom - top))).toFixed(2) +
      "%",
  );
}
