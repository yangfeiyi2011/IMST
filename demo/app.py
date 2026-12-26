"""轴承监测终端 · 演示服务端

回放 11 段真实六通道测量数据（3 轴加速度 + 2 路电涡流 + 1 路转速脉冲），
按顺序轮换，模拟一台终端在测量不同轴承。

上电后停在"待启动"，必须人工按启动键才进入流程：

    待启动 --启动--> 自检中 --判据通过--> 监测中
                        |                   |
                        +--判据不通过--> 监测不可用

监测中按停止键结束本次会话，把每秒一行的特征值存成 CSV，终端保持供电，
回到"待启动"等待下一次人工启动。

页面上的启动/停止按钮是物理按键的替身；物理按键接好后自动接管，
两条入口走的是同一套状态机，不会各存一份。
"""

from __future__ import annotations

import atexit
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
from gpio_io import Hardware
from realdata import load_all
from session import CHECK, RUN, UNAVAIL, WAIT, Session

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(os.path.join(BASE, "..", "data", "huang"))
REC_DIR = os.path.join(BASE, "records")

WINDOW_SECONDS = 1.0      # 判定用的滑动窗口
MONITOR_SECONDS = 6.0     # 每组数据的回放时长
STILL_PEAK = 1e-3         # 三轴峰值低于 1 mV → 设备未运转

app = Flask(__name__)


def _zero_metrics():
    return {"rms_x": 0.0, "rms_y": 0.0, "rms_z": 0.0,
            "rpm": 0.0, "eddy1": 0.0, "eddy2": 0.0}


class Player:
    """回放器。只在会话处于自检中/监测中时推进时间轴。"""

    def __init__(self, session: Session):
        items = load_all(DATA_DIR)
        if not items:
            raise RuntimeError(f"未找到数据文件：{DATA_DIR}")
        self.items = items
        self.total = len(items)
        self.cycle = MONITOR_SECONDS * self.total

        self.session = session
        self.hw = None
        self.lock = threading.Lock()
        self.timeline = deque(maxlen=6000)          # (t, [ax, ay, az, e1, e2])
        self.t = 0.0

        self.item_index = 0
        self.metrics = _zero_metrics()
        self.diag = "normal"
        self.still = False
        self.pattern = "idle"                       # 与网页指示灯、物理灯共用
        self.status = "待启动"
        self.hint = "按启动键开始自检"

        # 原始波形录制：与会话特征值记录是两件独立的事，互不影响
        self.recording = False
        self.rec_buffer = []

        threading.Thread(target=self._run, daemon=True).start()

    # ------------------------------------------------------------------
    # 时间轴
    # ------------------------------------------------------------------
    def _position(self, t: float):
        """把累计时间换算成 (第几组数据, 组内第几秒)。"""
        pos = t % self.cycle
        idx = int(pos / MONITOR_SECONDS)
        return idx, pos - idx * MONITOR_SECONDS

    def _values_at(self, t: float):
        idx, local = self._position(t)
        item = self.items[idx]
        i = int(local * item.fs) % len(item.t)
        ch = item.channels
        return [float(ch["acc_x"][i]), float(ch["acc_y"][i]), float(ch["acc_z"][i]),
                float(ch["eddy1"][i]), float(ch["eddy2"][i])]

    def _run(self):
        last = time.time()
        last_eval = 0.0
        while True:
            time.sleep(0.02)
            now = time.time()
            dt = min(now - last, 0.2)
            last = now
            due = now - last_eval >= 1.0

            with self.lock:
                if self.session.state not in (WAIT, UNAVAIL):
                    fs = self.items[self._position(self.t)[0]].fs
                    for _ in range(int(dt * fs)):
                        self.t += 1.0 / fs
                        vals = self._values_at(self.t)
                        self.timeline.append((self.t, vals))
                        if self.recording:
                            self.rec_buffer.append((self.t, vals))

                if due:
                    last_eval = now
                    self._evaluate_locked()

    # ------------------------------------------------------------------
    # 判定
    # ------------------------------------------------------------------
    def _set(self, pattern, status, hint):
        self.pattern, self.status, self.hint = pattern, status, hint
        if self.hw is not None:
            self.hw.show(pattern)

    def _evaluate_locked(self):
        """每秒评估一次，行为取决于会话当前状态。"""
        st = self.session.state

        if st == WAIT:
            self.metrics = _zero_metrics()
            self.still = False
            self._set("idle", "待启动", "按启动键开始自检")
            return

        if st == UNAVAIL:
            self.metrics = _zero_metrics()
            self._set("err", "监测不可用", self.session.reason)
            return

        idx, _ = self._position(self.t)
        item = self.items[idx]
        self.item_index = idx

        n = int(WINDOW_SECONDS * item.fs)
        if len(self.timeline) < n:
            return

        win = np.array([v for _, v in list(self.timeline)[-n:]])
        ac = win.copy()
        ac[:, :3] -= ac[:, :3].mean(axis=0)      # 去掉直流分量，只看振动
        acc_peak = float(np.max(np.abs(ac[:, :3])))
        self.still = acc_peak < STILL_PEAK

        self.metrics = {
            "rms_x": round(float(np.sqrt(np.mean(ac[:, 0] ** 2))) * 1000, 3),   # mV
            "rms_y": round(float(np.sqrt(np.mean(ac[:, 1] ** 2))) * 1000, 3),
            "rms_z": round(float(np.sqrt(np.mean(ac[:, 2] ** 2))) * 1000, 3),
            "rpm": round(float(item.rpm), 0),
            "eddy1": round(float(np.mean(win[:, 3])), 3),                        # V
            "eddy2": round(float(np.mean(win[:, 4])), 3),
        }

        # ---- 自检中：设备未运转就继续等，传感器坏了才判不可用 ----
        if st == CHECK:
            if self.still:
                self._set("idle", "自检中", "设备未运转，等待工况")
                return
            if not item.pulse_ok:
                self.session.enter_unavailable("转速传感器无有效脉冲")
                self._set("err", "监测不可用", "转速传感器无有效脉冲")
                return
            self.session.enter_run()
            self._set("ok", "监测中", "自检通过，开始判定")
            return

        # ---- 监测中 ----
        if self.still:
            # 转速为 0 且三轴无振动：设备停机，工况不适用，不判定也不中断会话
            self._set("off", "设备停机", "转速为 0，三轴无振动")
            return

        if not item.pulse_ok:
            # 有振动但转速通道没脉冲：转速传感器故障
            self.session.enter_unavailable("转速传感器无有效脉冲")
            self._set("err", "监测不可用", "转速传感器无有效脉冲")
            return

        result = diagnose(
            {"acc_x": ac[:, 0], "acc_y": ac[:, 1], "acc_z": ac[:, 2],
             "eddy1": win[:, 3], "eddy2": win[:, 4]},
            item.rpm,
        )
        self.diag = result.get("code", "normal")
        label = result.get("label", "正常")
        if self.diag == "abnormal":
            self._set("bad", label, "诊断模型返回异常")
        else:
            self._set("ok", label, "采集正常")

        self.session.add_row([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            self.metrics["rms_x"], self.metrics["rms_y"], self.metrics["rms_z"],
            self.metrics["rpm"], self.metrics["eddy1"], self.metrics["eddy2"],
            self.status, label,
        ])

    # ------------------------------------------------------------------
    def reset(self):
        """启动新会话时把时间轴和数据清空，从第 1 组数据重新开始。"""
        with self.lock:
            self.t = 0.0
            self.timeline.clear()
            self.metrics = _zero_metrics()
            self.diag = "normal"
            self.still = False

    def snapshot(self, since: float):
        with self.lock:
            pts = [p for p in self.timeline if p[0] > since]
            idx, _ = self._position(self.t)
            item = self.items[idx]
            return {
                "t": round(self.t, 4),
                "state": self.pattern,
                "status": self.status,
                "hint": self.hint,
                "metrics": self.metrics,
                "recording": self.recording,
                "item": {
                    "index": idx + 1,
                    "total": self.total,
                    "name": item.name,
                    "rpm": round(item.rpm, 0),
                },
                "samples": [[round(t, 4)] + [round(v, 7) for v in vals]
                            for t, vals in pts],
                "session": self.session.snapshot(),
            }

    # ------------------------------------------------------------------
    # 原始波形录制（REC_*.csv）：只在有数据产生时才允许开始
    # ------------------------------------------------------------------
    def start_record(self):
        with self.lock:
            if self.recording or self.session.state not in (CHECK, RUN):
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
            self.rec_buffer = []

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


session = Session(REC_DIR)
player = Player(session)


# ----------------------------------------------------------------------
# 两个按键的统一入口：网页按钮和物理按键都走这里
# ----------------------------------------------------------------------
def do_start():
    # 上一次会话若因判不可用而残留录制，先存盘再开新会话
    player.stop_record()
    ok, message = session.press_start()
    if ok:
        player.reset()
        player._set("idle", "自检中", "正在检查传感器与工况")
    return ok, message


def do_stop():
    # 停止会话时若还在录原始波形，一并保存，避免录了一半被丢掉
    wave = player.stop_record()
    ok, saved = session.press_stop()
    if ok:
        player._set("idle", "待启动", "按启动键开始自检")
    return ok, saved, wave


hw = Hardware(on_start=do_start, on_stop=do_stop)
player.hw = hw
atexit.register(hw.close)


# ----------------------------------------------------------------------
# 接口
# ----------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/state")
def api_state():
    since = float(request.args.get("since", -1))
    return jsonify(player.snapshot(since))


@app.route("/api/press/start", methods=["POST"])
def api_press_start():
    ok, message = do_start()
    return jsonify({"ok": ok, "message": message})


@app.route("/api/press/stop", methods=["POST"])
def api_press_stop():
    ok, saved, wave = do_stop()
    return jsonify({"ok": ok, "saved": saved, "wave": wave})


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
    print("服务已启动")
    print(f"  本机访问：  http://127.0.0.1:{port}")
    print(f"  其他设备：  http://{ip}:{port}")
    print(f"  物理按键：  {hw.backend_name if hw.available else '未检测到，用页面按钮代替'}")
    # 只有带图形界面（有 DISPLAY）时才自动开浏览器，
    # 香橙派这类纯文本控制台调 webbrowser 会报 "no method available"。
    if os.environ.get("DISPLAY"):
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    # 监听 0.0.0.0：同一网络内的其他设备可通过本机 IP 访问，
    # 对应真实终端"其他设备连接热点后访问页面"的场景。
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
