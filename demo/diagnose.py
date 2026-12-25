"""诊断入口。

正式系统中，这里接入既有的异常检测模型：输入六通道窗口数据和转速，
输出轴承状态。当前为占位实现，固定返回"正常"。

替换时只改本文件的函数体，调用方无需改动。
"""

from __future__ import annotations


def diagnose(channels: dict, rpm: float) -> dict:
    """给出轴承状态。

    参数:
        channels: 六通道窗口数据，键为 acc_x / acc_y / acc_z / eddy1 / eddy2
        rpm:      当前转速（转/分）

    返回:
        {"code": "normal" | "abnormal", "label": "正常" | "异常"}
    """
    # TODO: 替换为既有的异常检测模型
    return {"code": "normal", "label": "正常"}
