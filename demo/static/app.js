// 轴承监测终端 · 前端
// 每 180 ms 向后端要一次新数据，追加到缓冲区，分别画加速度和位移两幅波形。

const S = {
  t: -1,
  pts: [],            // [t, acc_x, acc_y, acc_z, eddy1, eddy2]
  windowSec: 1.0,
};

const ACC_COLORS = ["#4c9aff", "#22c55e", "#f59e0b"];
const DISP_COLORS = ["#a78bfa", "#f472b6"];

const el = {
  lamp: document.getElementById("lamp"),
  statusText: document.getElementById("statusText"),
  statusHint: document.getElementById("statusHint"),
  clock: document.getElementById("clock"),
  subInfo: document.getElementById("subInfo"),
  accScale: document.getElementById("accScale"),
  dispScale: document.getElementById("dispScale"),
  mRmsX: document.getElementById("mRmsX"),
  mRmsY: document.getElementById("mRmsY"),
  mRmsZ: document.getElementById("mRmsZ"),
  mRpm: document.getElementById("mRpm"),
  mEddy1: document.getElementById("mEddy1"),
  mEddy2: document.getElementById("mEddy2"),
  btnStart: document.getElementById("btnStart"),
  btnStop: document.getElementById("btnStop"),
  recState: document.getElementById("recState"),
  recList: document.getElementById("recList"),
  btnRecStart: document.getElementById("btnRecStart"),
  btnRecStop: document.getElementById("btnRecStop"),
  waveRecState: document.getElementById("waveRecState"),
};

let lastRecMsg = "";      // 最近一次保存原始波形的提示
let wasRecording = false; // 用于检测录制结束，好刷新文件列表

const accCanvas = document.getElementById("waveAcc");
const dispCanvas = document.getElementById("waveDisp");

// ---------- 绘图 ----------
function drawWave(canvas, cols, colors, opts) {
  const ctx = canvas.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth;
  const h = canvas.clientHeight;
  if (!w || !h) return;

  const cw = Math.floor(w * dpr), ch = Math.floor(h * dpr);
  if (canvas.width !== cw || canvas.height !== ch) {
    canvas.width = cw;
    canvas.height = ch;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const padTop = 8, padBottom = 16;
  const y0 = padTop;
  const yH = h - padTop - padBottom;
  const mid = y0 + yH / 2;

  // 横向网格
  ctx.strokeStyle = "#1b2430";
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = y0 + (yH / 4) * i;
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(w, y);
    ctx.stroke();
  }

  const tEnd = S.t;
  const tStart = tEnd - S.windowSec;
  const pts = S.pts.filter((p) => p[0] >= tStart);

  ctx.fillStyle = "#8b949e";
  ctx.font = "11px system-ui, sans-serif";
  ctx.textAlign = "left";

  if (pts.length < 2) {
    ctx.fillText("等待数据…", 8, y0 + 12);
    opts.scaleEl.textContent = "—";
    return;
  }

  // 相对模式下各通道减去自身均值（只显示波动）
  const means = cols.map((c) =>
    opts.relative ? pts.reduce((a, p) => a + p[c], 0) / pts.length : 0
  );

  let peak = 0;
  for (let k = 0; k < cols.length; k++) {
    for (const p of pts) {
      const v = (p[cols[k]] - means[k]) * opts.scale;
      if (Math.abs(v) > peak) peak = Math.abs(v);
    }
  }
  peak = peak > 0 ? peak * 1.15 : 1e-3;

  // 幅值刻度
  const fmt = (v) => (v >= 1 ? v.toFixed(1) : v.toFixed(2));
  ctx.fillText(`+${fmt(peak)} ${opts.unit}`, 6, y0 + 11);
  ctx.fillText(`-${fmt(peak)} ${opts.unit}`, 6, y0 + yH - 3);
  opts.scaleEl.textContent = `±${fmt(peak)} ${opts.unit}`;

  // 波形
  ctx.lineWidth = 1.1;
  ctx.lineJoin = "round";
  for (let k = 0; k < cols.length; k++) {
    ctx.strokeStyle = colors[k];
    ctx.beginPath();
    let started = false;
    for (const p of pts) {
      const v = (p[cols[k]] - means[k]) * opts.scale;
      const x = ((p[0] - tStart) / S.windowSec) * w;
      const y = mid - (v / peak) * (yH / 2);
      if (!started) {
        ctx.moveTo(x, y);
        started = true;
      } else {
        ctx.lineTo(x, y);
      }
    }
    ctx.stroke();
  }
}

function drawAll() {
  drawWave(accCanvas, [1, 2, 3], ACC_COLORS,
    { scale: 1000, unit: "mV", relative: false, scaleEl: el.accScale });
  drawWave(dispCanvas, [4, 5], DISP_COLORS,
    { scale: 1, unit: "V", relative: true, scaleEl: el.dispScale });
}

// ---------- 状态 ----------
function updateStatus(d) {
  el.lamp.className = "lamp " + (d.state || "off");
  el.statusText.textContent = d.status || "—";
  el.statusHint.textContent = d.hint || "";

  const m = d.metrics || {};
  el.mRmsX.textContent = (m.rms_x || 0).toFixed(3);
  el.mRmsY.textContent = (m.rms_y || 0).toFixed(3);
  el.mRmsZ.textContent = (m.rms_z || 0).toFixed(3);
  el.mRpm.textContent = Math.round(m.rpm || 0);
  el.mEddy1.textContent = (m.eddy1 || 0).toFixed(3);
  el.mEddy2.textContent = (m.eddy2 || 0).toFixed(3);

  if (d.item) {
    el.subInfo.textContent = `六通道采集 · 样本 ${d.item.index}/${d.item.total} · ${d.item.name}`;
  }

  // 会话状态：启动键只在待启动/监测不可用时可用，停止键只在进行中可用
  const s = d.session || {};
  const st = s.state || "wait";
  el.btnStart.disabled = !(st === "wait" || st === "unavail");
  el.btnStop.disabled = !(st === "check" || st === "run" || st === "unavail");

  // 原始波形录制：只有会话在采集数据时才允许开始
  const canRec = st === "check" || st === "run";
  el.btnRecStart.disabled = !canRec || !!d.recording;
  el.btnRecStop.disabled = !d.recording;
  el.waveRecState.textContent = d.recording ? "录制中…" : (lastRecMsg || "未录制");

  if (st === "run") {
    el.recState.textContent = `监测中 · 已记 ${s.rows || 0} 条`;
  } else if (st === "check") {
    el.recState.textContent = "自检中…";
  } else if (st === "unavail") {
    el.recState.textContent = "监测不可用";
  } else if (s.last_saved) {
    el.recState.textContent = `已保存 ${s.last_saved.name}`;
  } else {
    el.recState.textContent = "待启动";
  }
}

// ---------- 轮询 ----------
async function poll() {
  try {
    const res = await fetch(`/api/state?since=${S.t}`);
    const d = await res.json();
    // 重新启动后时间轴会回到 0，待启动时也没有新数据，两种情况都清空波形
    if (d.t < S.t || (d.session && d.session.state === "wait")) {
      S.pts = [];
    }
    S.t = d.t;
    if (d.samples && d.samples.length) {
      for (const s of d.samples) S.pts.push(s);
      const cutoff = d.t - S.windowSec - 0.5;
      while (S.pts.length && S.pts[0][0] < cutoff) S.pts.shift();
    }
    updateStatus(d);
    drawAll();
    // 录制结束（手动停止或随会话停止自动保存）后刷新文件列表
    if (wasRecording && !d.recording) refreshRecords();
    wasRecording = !!d.recording;
  } catch (e) {
    /* 单次失败忽略，下次继续 */
  }
  setTimeout(poll, 180);
}

// ---------- 录制 ----------
async function refreshRecords() {
  const list = await (await fetch("/api/records")).json();
  if (!list.length) {
    el.recList.innerHTML = '<li class="empty">暂无记录</li>';
    return;
  }
  el.recList.innerHTML = list
    .map((r) => `<li><a href="/records/${r.name}" download>${r.name}</a><span class="kb">${r.kb} KB</span></li>`)
    .join("");
}

// 页面上这两个按钮是物理启动键/停止键的替身，走的是同一套状态机
el.btnStart.addEventListener("click", async () => {
  await fetch("/api/press/start", { method: "POST" });
});

el.btnStop.addEventListener("click", async () => {
  const r = await (await fetch("/api/press/stop", { method: "POST" })).json();
  if (r.saved || r.wave) refreshRecords();
  if (r.wave) lastRecMsg = `已存 ${r.wave.name}`;
});

// 原始波形录制：独立于会话启停，想录就录，随会话停止自动保存
el.btnRecStart.addEventListener("click", async () => {
  await fetch("/api/record/start", { method: "POST" });
});

el.btnRecStop.addEventListener("click", async () => {
  const r = await (await fetch("/api/record/stop", { method: "POST" })).json();
  lastRecMsg = r.ok ? `已存 ${r.record.points} 点` : "录制太短，未保存";
  refreshRecords();
});

// ---------- 时钟 ----------
function tickClock() {
  el.clock.textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
}

window.addEventListener("resize", drawAll);

tickClock();
setInterval(tickClock, 1000);
refreshRecords();
poll();
