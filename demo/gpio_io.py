"""物理按键与三色指示灯。

按 26 针排针的物理位置接线，三套编号对照：

    用途      物理位置   gpio 命令(wPi)   引脚名    gpiod 序号
    启动键    12         6                PC11      75
    停止键    16         9                PC15      79
    绿灯      18         10               PC14      78
    黄灯      22         13               PC7       71
    红灯      24         15               PH9       233（预留，暂不启用）
    接地      14 或 20   —                —         —

灯的含义（与网页上的指示灯完全一致）：

    黄灯慢闪  待启动 / 自检中
    绿灯常亮  监测中且诊断正常
    黄灯常亮  监测中且诊断异常
    黄灯快闪  监测不可用
    红灯      预留，故障规则通过标注样本验证后才启用

两级后端，按顺序自动尝试，都不行就降级为"无硬件"（网页按钮代替）：

    1. OPi.GPIO  厂商 Python 库，写法最简单，但不一定认这块板子
    2. gpiod     内核正统接口，按引脚名字找，不依赖厂商库
    3. 无        所有动作空转，调用方不用区分

注意：这块板子 wiringOP 的内部上拉寄存器对不上 H616，实测不可用。
按键必须外接 10kΩ 上拉电阻到 3.3V，否则读数悬空、按键不动作。

单独自检（在香橙派上跑这个，能立刻看出哪个后端能用）：

    sudo python3 gpio_io.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback

PHYSICAL = {
    "btn_start": 12,
    "btn_stop": 16,
    "led_green": 18,
    "led_yellow": 22,
    "led_red": 24,
}

# gpiod 用的引脚序号，取自本机 gpio readall 输出的 GPIO 列。
# 实测：这块板子的内核不给引脚起名字（288 根引脚全部无名），
# 所以只能按序号找。序号 = 组号 × 32 + 组内编号，PC11 即 2×32+11 = 75。
GPIOD_OFFSET = {
    "btn_start": 75,     # PC11，物理 12
    "btn_stop": 79,      # PC15，物理 16
    "led_green": 78,     # PC14，物理 18
    "led_yellow": 71,    # PC7，物理 22
    "led_red": 233,      # PH9，物理 24
}

DEBOUNCE_S = 0.20   # 消抖窗口：这段时间内的重复触发一律忽略
SLOW_HALF = 0.80    # 慢闪：0.8 秒亮、0.8 秒灭
FAST_HALF = 0.20    # 快闪：0.2 秒亮、0.2 秒灭


# ----------------------------------------------------------------------
# 后端一：OPi.GPIO，按物理位置编号
# ----------------------------------------------------------------------
class _OPiBackend:
    name = "OPi.GPIO"

    def __init__(self):
        self.GPIO = None
        self.error = ""

    def setup(self):
        try:
            import OPi.GPIO as GPIO
        except Exception:
            self.error = traceback.format_exc()
            return False
        try:
            GPIO.setmode(GPIO.BOARD)
            GPIO.setwarnings(False)
            for key in ("btn_start", "btn_stop"):
                pin = PHYSICAL[key]
                try:
                    GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
                except Exception:
                    GPIO.setup(pin, GPIO.IN)
            for key in ("led_green", "led_yellow", "led_red"):
                GPIO.setup(PHYSICAL[key], GPIO.OUT, initial=GPIO.LOW)
        except Exception:
            self.error = traceback.format_exc()
            try:
                GPIO.cleanup()
            except Exception:
                pass
            return False
        self.GPIO = GPIO
        return True

    def read(self, key):
        return self.GPIO.input(PHYSICAL[key])

    def write(self, key, val):
        self.GPIO.output(PHYSICAL[key], self.GPIO.HIGH if val else self.GPIO.LOW)

    def close(self):
        try:
            self.GPIO.cleanup()
        except Exception:
            pass


# ----------------------------------------------------------------------
# 后端二：gpiod，按内核引脚名找，不依赖厂商库
# ----------------------------------------------------------------------
class _GpiodBackend:
    name = "gpiod"

    def __init__(self):
        self.gpiod = None
        self.chip = None
        self.lines = {}
        self.error = ""

    def setup(self):
        try:
            import gpiod
        except Exception:
            self.error = traceback.format_exc()
            return False
        chip = None
        try:
            chip = self._find_chip(gpiod)
            lines = {key: chip.get_line(off) for key, off in GPIOD_OFFSET.items()}
            for key in ("btn_start", "btn_stop"):
                self._request_input(gpiod, lines[key])
            for key in ("led_green", "led_yellow", "led_red"):
                self._request_output(gpiod, lines[key])
        except Exception:
            self.error = traceback.format_exc()
            try:
                chip.close()
            except Exception:
                pass
            return False
        self.gpiod = gpiod
        self.chip = chip
        self.lines = lines
        return True

    @staticmethod
    def _find_chip(gpiod):
        """挑引脚数量够多的那个芯片。

        排针对应的是主控的引脚控制器（本机 288 根），
        另一个只有 32 根的是电源管理芯片的，不能用。
        """
        need = max(GPIOD_OFFSET.values())
        for i in range(4):
            try:
                chip = gpiod.Chip(f"/dev/gpiochip{i}")
                if chip.num_lines() > need:
                    return chip
                chip.close()
            except Exception:
                continue
        raise RuntimeError(f"没找到引脚数大于 {need} 的 GPIO 芯片")

    @staticmethod
    def _request_input(gpiod, line):
        flag = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_UP", None)
        if flag is not None:
            try:
                line.request(consumer="monitor", type=gpiod.LINE_REQ_DIR_IN, flags=flag)
                return
            except Exception:
                pass
        line.request(consumer="monitor", type=gpiod.LINE_REQ_DIR_IN)

    @staticmethod
    def _request_output(gpiod, line):
        try:
            line.request(consumer="monitor", type=gpiod.LINE_REQ_DIR_OUT, default_val=0)
        except TypeError:
            line.request(consumer="monitor", type=gpiod.LINE_REQ_DIR_OUT)
            line.set_value(0)

    def read(self, key):
        return self.lines[key].get_value()

    def write(self, key, val):
        self.lines[key].set_value(1 if val else 0)

    def close(self):
        for line in self.lines.values():
            try:
                line.release()
            except Exception:
                pass
        try:
            self.chip.close()
        except Exception:
            pass


# ----------------------------------------------------------------------
# 对外接口
# ----------------------------------------------------------------------
class Hardware:
    """两个按键 + 三个灯。没有可用后端时 available 为 False，所有动作空转。"""

    def __init__(self, on_start, on_stop):
        self.on_start = on_start
        self.on_stop = on_stop
        self.pattern = "idle"
        self.backend = None
        self.backend_name = "none"
        self.errors = []          # 每个后端失败的真实原因，自检时打印

        for cls in (_OPiBackend, _GpiodBackend):
            b = cls()
            if b.setup():
                self.backend = b
                self.backend_name = b.name
                break
            self.errors.append((b.name, b.error))

        self.available = self.backend is not None
        self._running = False
        self._last = {"start": 1, "stop": 1}      # 上一轮电平，用于边沿判断
        self._t_press = {"start": 0.0, "stop": 0.0}
        self._written = {}                        # 灯的电平缓存，只在变化时写

        if self.available:
            self._running = True
            threading.Thread(target=self._poll_buttons, daemon=True).start()
            threading.Thread(target=self._poll_leds, daemon=True).start()

    # ------------------------------------------------------------------
    def show(self, pattern: str):
        """设置灯的样式：idle / ok / bad / err / off。"""
        self.pattern = pattern

    def close(self):
        self._running = False
        if self.backend is not None:
            self.backend.close()

    # ------------------------------------------------------------------
    def _poll_buttons(self):
        while self._running:
            time.sleep(0.02)
            now = time.time()
            for name, key, cb in (("start", "btn_start", self.on_start),
                                  ("stop", "btn_stop", self.on_stop)):
                try:
                    cur = self.backend.read(key)
                except Exception:
                    continue
                # 只在"上一轮松开、这一轮按下"的瞬间触发一次，按住不放不会连发
                if self._last[name] == 1 and cur == 0 and now - self._t_press[name] > DEBOUNCE_S:
                    self._t_press[name] = now
                    try:
                        cb()
                    except Exception:
                        pass
                self._last[name] = cur

    def _poll_leds(self):
        while self._running:
            time.sleep(0.05)
            green, yellow, red = self._levels()
            for key, val in (("led_green", green), ("led_yellow", yellow), ("led_red", red)):
                if self._written.get(key) == val:
                    continue
                try:
                    self.backend.write(key, val)
                    self._written[key] = val
                except Exception:
                    pass

    def _levels(self):
        p = self.pattern
        if p == "ok":
            return 1, 0, 0
        if p == "bad":
            return 0, 1, 0
        if p == "idle":
            return 0, self._phase(SLOW_HALF), 0
        if p == "err":
            return 0, self._phase(FAST_HALF), 0
        return 0, 0, 0

    @staticmethod
    def _phase(half: float):
        return 1 if (time.time() % (half * 2)) < half else 0


# ----------------------------------------------------------------------
# 自检：直接跑这个文件，看后端能不能用、按键有没有反应
# ----------------------------------------------------------------------
if __name__ == "__main__":
    def _say(what):
        print(f"  [{time.strftime('%H:%M:%S')}] {what}")

    hw = Hardware(on_start=lambda: _say("检测到启动键按下"),
                  on_stop=lambda: _say("检测到停止键按下"))

    print(f"后端：{hw.backend_name}")
    if not hw.available:
        print("没有可用的 GPIO 后端。物理按键不可用，网页按钮仍能正常工作。")
        for name, err in hw.errors:
            print(f"\n----- {name} 失败原因 -----")
            print(err.strip().splitlines()[-1] if err else "（无详细信息）")
            if os.environ.get("GPIO_DEBUG"):
                print(err)
        print("\n先确认：是不是用 root 跑的（sudo），以及 venv 是否已打开系统库开关。")
        sys.exit(1)

    print("接下来依次点亮：黄灯慢闪 → 绿灯 → 黄灯常亮 → 黄灯快闪 → 全灭")
    print("同时按一按启动键和停止键，看有没有打印。25 秒后自动结束。")
    try:
        for pattern, secs in (("idle", 6), ("ok", 4), ("bad", 4), ("err", 6), ("off", 5)):
            hw.show(pattern)
            print(f"  灯：{pattern}")
            time.sleep(secs)
    except KeyboardInterrupt:
        pass
    finally:
        hw.show("off")
        time.sleep(0.3)
        hw.close()
        print("已结束，引脚已恢复。")
