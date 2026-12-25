"""真实六通道测量数据：读取 CSV、拆分通道、计算转速。

数据列：采样序号, 相对时间_s, CH00_X加速度_V, CH01_Y加速度_V, CH02_Z加速度_V,
       CH03_电涡流1_V, CH04_电涡流2_V, CH05_转速脉冲_V

全程保持电压单位，不做灵敏度换算——传感器系数未确认时，
显示实测电压比编造一个加速度值更可靠。
"""

from __future__ import annotations

import csv
import glob
import os

import numpy as np

# 转速脉冲有效性判据（阈值取自 11 个实测文件的统计结果）
PULSE_P2P_MIN = 2.0        # 峰峰值低于 2 V → 传感器无信号
PULSE_CV_MAX = 0.1         # 间隔变异系数大于 0.1 → 噪声边沿，不是真脉冲
RPM_MIN, RPM_MAX = 10.0, 3000.0

CH_COLUMNS = {
    "acc_x": 2, "acc_y": 3, "acc_z": 4,
    "eddy1": 5, "eddy2": 6, "tacho": 7,
}


def rpm_from_pulse(t: np.ndarray, p: np.ndarray):
    """从转速脉冲算转速，返回 (rpm, 脉冲是否有效)。假定一转一个脉冲。"""
    if float(p.max() - p.min()) < PULSE_P2P_MIN:
        return 0.0, False

    thr = (float(p.max()) + float(p.min())) / 2.0
    edges = np.where((p[:-1] < thr) & (p[1:] >= thr))[0]
    if len(edges) < 3:
        return 0.0, False

    interval = np.diff(t[edges])
    cv = float(interval.std() / interval.mean())
    if cv > PULSE_CV_MAX:
        return 0.0, False

    rpm = 60.0 / float(interval.mean())
    if not (RPM_MIN <= rpm <= RPM_MAX):
        return 0.0, False
    return rpm, True


class Measurement:
    """一段六通道测量数据。"""

    def __init__(self, path: str):
        rows = None
        for enc in ("utf-8-sig", "gbk"):          # 各文件编码不统一，依次尝试
            try:
                with open(path, encoding=enc, newline="") as f:
                    rows = list(csv.reader(f))
                break
            except UnicodeDecodeError:
                continue
        if rows is None:
            raise RuntimeError(f"无法识别文件编码：{path}")
        data = np.array(rows[1:], dtype=float)

        self.path = path
        self.name = os.path.splitext(os.path.basename(path))[0]
        self.t = data[:, 1]
        self.fs = 1.0 / float(np.median(np.diff(self.t)))
        self.duration = float(self.t[-1])
        self.channels = {k: data[:, i] for k, i in CH_COLUMNS.items()}
        self.rpm, self.pulse_ok = rpm_from_pulse(self.t, self.channels["tacho"])


def load_all(folder: str):
    """按文件名顺序读入目录下所有 CSV。"""
    return [Measurement(p) for p in sorted(glob.glob(os.path.join(folder, "*.csv")))]
