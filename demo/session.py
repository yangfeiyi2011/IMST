"""监测会话状态机。

上电后停在"待启动"，必须人工按启动键才进入流程；断电重启后同样回到
"待启动"，不记忆上一次的状态。

    待启动 --启动键--> 自检中 --判据通过--> 监测中
                          |                   |
                          +--判据不通过-------+--> 监测不可用

    任何进行中的状态 --停止键--> 保存本次记录 --> 待启动

状态只被两个按键改变，其它模块只读，避免"网页和物理按键各存一份"的错乱。
"""

from __future__ import annotations

import csv
import os
import threading
from datetime import datetime

WAIT = "wait"        # 待启动：上电默认，不采集
CHECK = "check"      # 自检中：检查传感器与工况，未通过前不判定
RUN = "run"          # 监测中：正常采集并判定
UNAVAIL = "unavail"  # 监测不可用：判据不通过，等待人工处理

HEADER = ["time", "rms_x_mV", "rms_y_mV", "rms_z_mV",
          "rpm", "eddy1_V", "eddy2_V", "status", "diagnosis"]


class Session:
    def __init__(self, record_dir: str):
        self.record_dir = record_dir
        self.lock = threading.Lock()
        self.state = WAIT
        self.reason = ""
        self.started_at = None
        self.rows = []
        self.last_saved = None

    # ------------------------------------------------------------------
    # 两个按键
    # ------------------------------------------------------------------
    def press_start(self):
        """按下启动键。只有待启动、监测不可用时受理，其余状态一律忽略。"""
        with self.lock:
            if self.state not in (WAIT, UNAVAIL):
                return False, "当前状态不接受启动"
            self.state = CHECK
            self.reason = ""
            self.rows = []
            self.started_at = datetime.now()
            return True, "已进入自检"

    def press_stop(self):
        """按下停止键。保存本次会话的特征值记录，回到待启动。"""
        with self.lock:
            if self.state == WAIT:
                return False, None
            saved = self._save_locked()
            self.state = WAIT
            self.reason = ""
            self.rows = []
            self.started_at = None
            return True, saved

    # ------------------------------------------------------------------
    # 状态迁移（只能由数据侧推动）
    # ------------------------------------------------------------------
    def enter_run(self):
        with self.lock:
            if self.state == CHECK:
                self.state = RUN
                return True
            return False

    def enter_unavailable(self, reason: str):
        with self.lock:
            if self.state in (CHECK, RUN):
                self.state = UNAVAIL
                self.reason = reason
                return True
            return False

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------
    def add_row(self, row: list):
        with self.lock:
            if self.state == RUN:
                self.rows.append(row)

    def _save_locked(self):
        if not self.rows or self.started_at is None:
            return None
        os.makedirs(self.record_dir, exist_ok=True)
        name = self.started_at.strftime("MON_%Y%m%d_%H%M%S.csv")
        path = os.path.join(self.record_dir, name)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            w.writerows(self.rows)
        self.last_saved = {"name": name, "rows": len(self.rows)}
        return self.last_saved

    def snapshot(self):
        with self.lock:
            return {
                "state": self.state,
                "reason": self.reason,
                "rows": len(self.rows),
                "started": self.started_at.strftime("%H:%M:%S") if self.started_at else "",
                "last_saved": self.last_saved,
            }
