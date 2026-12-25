"""轴承监测终端 · 演示服务端

回放 11 段真实六通道测量数据（3 轴加速度 + 2 路电涡流 + 1 路转速脉冲），
按"自检 → 测量"的顺序轮换，模拟一台终端在测量不同轴承。
浏览器访问 http://127.0.0.1:5000 即"连上终端热点后看到的页面"。
"""

from __future__ import annotations

import csv
import os
import socket
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime

import numpy as np
from flask import Flask, jsonify, render_template, request, send_file

from diagnose import diagnose
from realdata import load_all

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(os.path.join(BASE, "..", "data", "huang"))
REC_DIR = os.path.join(BASE, "records")

WINDOW_SECONDS = 1.0      # 页面显示最近 1 秒
SELFTEST_SECONDS = 2.0    # 换轴承后的自检时长
MONITOR_SECONDS = 6.0     # 每段数据回放时长
STILL_PEAK = 1e-3         # 三轴峰值低于 1 mV → 设备未运转

app = Flask(__name__)


class Player:
    """按墙钟推进的回放器，顺序轮换"自检 → 测量 → 自检 → 测量"。"""

    def __init__(self):
        items = load_all(DATA_DIR)
        if not items:
            raise RuntimeError(f"未找到数据文件：{DATA_DIR}")
        self.total = len(items)

        # 时间线：(是否自检, 数据段, 序号, 起点, 时长)
        self.segments = []
        start = 0.0
        for idx, item in enumerate(items):
            self.segments.append((True, None, idx, start, SELFTEST_SECONDS))
            start += SELFTEST_SECONDS
            self.segments.append((False, item, idx, start, MONITOR_SECONDS))
            start += MONITOR_SECONDS
        self.cycle = start

        self.lock = threading.Lock()
        self.timeline = deque(maxlen=6000)          # (t, [ax, ay, az, e1, e2])
        self.t = 0.0

        self.phase = "selftest"
        self.status = "自检中"
        self.state = "idle"
        self.hint = "设备停机 / 正在自检"
        self.item_index = 0
        self.metrics = {"rms_x": 0.0, "rms_y": 0.0, "rms_z": 0.0,
                        "rpm": 0.0, "eddy1": 0.0, "eddy2": 0.0}

        self.recording = False
        self.rec_buffer: list[tuple[float, list]] = []

        threading.Thread(target=self._run, daemon=True).start()

    # ------------------------------------------------------------------
    # 时间线
    # ------------------------------------------------------------------
    def _segment_at(self, t: float):
        pos = t % self.cycle
        for seg in self.segments:
            if pos < seg[3] + seg[4]:
                return seg, pos - seg[3]
        return self.segments[-1], 0.0

    def _values_at(self, t: float):
        """取某一时刻的六通道采样值（5 路信号，转速单独算）。"""
        seg, local = self._segment_at(t)
        is_self, item = seg[0], seg[1]
        if is_self or item is None:
            return [0.0, 0.0, 0.0, 0.0, 0.0], 1000.0

        i = int(local * item.fs) % len(item.t)
        ch = item.channels
        return [float(ch["acc_x"][i]), float(ch["acc_y"][i]), float(ch["acc_z"][i]),
                float(ch["eddy1"][i]), float(ch["eddy2"][i])], item.fs

    def _run(self):
        last = time.time()
        last_eval = 0.0
        while True:
            time.sleep(0.02)
            now = time.time()
            dt = min(now - last, 0.2)
            last = now

            with self.lock:
                seg, _ = self._segment_at(self.t)
                fs = seg[1].fs if seg[1] is not None else 1000.0
                new = int(dt * fs)
                if new <= 0:
                    continue

                for _ in range(new):
                    self.t += 1.0 / fs
                    vals, _ = self._values_at(self.t)
                    self.timeline.append((self.t, vals))
                    if self.recording:
                        self.rec_buffer.append((self.t, vals))

                if self.t - last_eval >= 1.0:
                    last_eval = self.t
                    self._evaluate()

    # ------------------------------------------------------------------
    # 状态判定
    # ------------------------------------------------------------------
    def _set_state(self, phase, status, state, hint):
        self.phase, self.status, self.state, self.hint = phase, status, state, hint

    def _evaluate(self):
        """每秒评估一次：系统状态 + 调用诊断模型。"""
        seg, local = self._segment_at(self.t)
        is_self, item, idx = seg[0], seg[1], seg[2]
        self.item_index = idx

        if is_self or local < 1.0:
            self._set_state("selftest", "自检中", "idle", "设备停机 / 正在自检")
            self.metrics = {"rms_x": 0.0, "rms_y": 0.0, "rms_z": 0.0,
                            "rpm": 0.0, "eddy1": 0.0, "eddy2": 0.0}
            return

        n = int(WINDOW_SECONDS * item.fs)
        if len(self.timeline) < n:
            return

        win = np.array([v for _, v in list(self.timeline)[-n:]])
        ac = win.copy()
        ac[:, :3] -= ac[:, :3].mean(axis=0)      # 去掉直流分量，只看振动
        acc_peak = float(np.max(np.abs(ac[:, :3])))

        self.metrics = {
            "rms_x": round(float(np.sqrt(np.mean(ac[:, 0] ** 2))) * 1000, 3),   # mV
            "rms_y": round(float(np.sqrt(np.mean(ac[:, 1] ** 2))) * 1000, 3),
            "rms_z": round(float(np.sqrt(np.mean(ac[:, 2] ** 2))) * 1000, 3),
            "rpm": round(float(item.rpm), 0),
            "eddy1": round(float(np.mean(win[:, 3])), 3),                        # V
            "eddy2": round(float(np.mean(win[:, 4])), 3),
        }

        if acc_peak < STILL_PEAK:
            # 三轴无振动：设备未运转（0 rpm 那一段走这里）
            self._set_state("monitor", "设备停机", "off", "转速为 0，三轴无振动")
            return

        if not item.pulse_ok:
            # 有振动但转速通道没有有效脉冲 → 转速传感器异常
            self._set_state("monitor", "监测不可用", "err", "转速传感器无有效脉冲")
            return

        result = diagnose(
            {"acc_x": ac[:, 0], "acc_y": ac[:, 1], "acc_z": ac[:, 2],
             "eddy1": win[:, 3], "eddy2": win[:, 4]},
            item.rpm,
        )
        if result.get("code") == "abnormal":
            self._set_state("monitor", result.get("label", "异常"), "bad", "诊断模型返回异常")
        else:
            self._set_state("monitor", result.get("label", "正常"), "ok", "采集正常")

    # ------------------------------------------------------------------
    # 对外数据
    # ------------------------------------------------------------------
    def snapshot(self, since: float):
        with self.lock:
            pts = [p for p in self.timeline if p[0] > since]
            seg, _ = self._segment_at(self.t)
            out = [[round(t, 4)] + [round(v, 7) for v in vals] for t, vals in pts]
            return {
                "t": round(self.t, 4),
                "phase": self.phase,
                "status": self.status,
                "state": self.state,
                "hint": self.hint,
                "metrics": self.metrics,
                "item": {
                    "index": seg[2] + 1,
                    "total": self.total,
                    "name": seg[1].name if seg[1] is not None else "—",
                    "rpm": round(seg[1].rpm, 0) if seg[1] is not None else 0,
                },
                "samples": out,
            }

    # ------------------------------------------------------------------
    # 录制
    # ------------------------------------------------------------------
    def start_record(self):
        with self.lock:
            if self.recording:
                return False
            self.recording = True
            self.rec_buffer = []
            return True

    def stop_record(self):
        with self.lock:
            if not self.recording:
                return None
            self.recording = False
            buf = list(self.rec_buffer)

        if len(buf) < 10:
            return None

        os.makedirs(REC_DIR, exist_ok=True)
        name = datetime.now().strftime("REC_%Y%m%d_%H%M%S.csv")
        with open(os.path.join(REC_DIR, name), "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["time_s", "acc_x_V", "acc_y_V", "acc_z_V", "eddy1_V", "eddy2_V"])
            for t, vals in buf:
                w.writerow([f"{t:.4f}"] + [f"{v:.7f}" for v in vals])
        return {"name": name, "points": len(buf),
                "seconds": round(buf[-1][0] - buf[0][0], 2)}


player = Player()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state")
def api_state():
    since = float(request.args.get("since", -1))
    return jsonify(player.snapshot(since))


@app.route("/api/record/start", methods=["POST"])
def api_rec_start():
    return jsonify({"ok": player.start_record()})


@app.route("/api/record/stop", methods=["POST"])
def api_rec_stop():
    rec = player.stop_record()
    return jsonify({"ok": rec is not None, "record": rec})


@app.route("/api/records")
def api_records():
    if not os.path.isdir(REC_DIR):
        return jsonify([])
    items = []
    for fn in sorted(os.listdir(REC_DIR), reverse=True):
        if fn.endswith(".csv"):
            p = os.path.join(REC_DIR, fn)
            items.append({"name": fn, "kb": round(os.path.getsize(p) / 1024, 1)})
    return jsonify(items[:8])


@app.route("/records/<name>")
def download(name):
    return send_file(os.path.join(REC_DIR, name), as_attachment=True)


def _lan_ip() -> str:
    """取本机在局域网中的地址，用于提示其他设备的访问入口。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    port = 5000
    ip = _lan_ip()
    print(f"服务已启动")
    print(f"  本机访问：  http://127.0.0.1:{port}")
    print(f"  其他设备：  http://{ip}:{port}")
    threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    # 监听 0.0.0.0：同一网络内的其他设备可通过本机 IP 访问，
    # 对应真实终端"其他设备连接热点后访问页面"的场景。
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
