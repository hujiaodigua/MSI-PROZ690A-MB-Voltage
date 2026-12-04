#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
psu_voltage.py — 读取 Linux 下 PC 主板 / 电源的电压传感器，
并显示 CPU 使用率、频率和封装功耗。

数据来源（按优先级）：
  1. /sys/class/hwmon/*       Super I/O (nct6687/nct6775/it87)、Corsair PSU、PMBus 等
  2. sensors -j               lm-sensors，用于 manual 模式下的标签和换算
  3. ipmitool sensor          服务器的 BMC / IPMI
  4. /proc/stat, cpufreq      CPU 使用率和频率
  5. Intel RAPL powercap      CPU 封装功耗（energy_uj 默认仅 root 可读）

典型用法：
  python3 psu_voltage.py
  python3 psu_voltage.py --all
  python3 psu_voltage.py --watch 2
  python3 psu_voltage.py --json
  python3 psu_voltage.py --config psu_rails.json

说明：
  - 主板 Super I/O 的 12V/5V/3.3V 是“主板分压采样点”的读数，不是 PSU
    输出端子上的精确值；不同主板精度通常为 ±2%~±5%，且部分通道可能未接线。
  - 读数只能反映电压，不能反映 PSU 的负载能力、纹波或电流。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

HWMON = Path("/sys/class/hwmon")
DMI = Path("/sys/class/dmi/id")

# ---------------------------------------------------------------------------
# 板级通道映射（用于 nct6687 驱动 manual=1 模式）
#
# manual=1 时驱动只暴露 in0..inN 的原始值，标签/倍率由 lm-sensors 配置完成。
# 这些内置表让脚本不依赖 /etc/sensors.d 也能正确显示。
# 数据来自 vendor/nct6687d/sensors.d/Z690_PRO_A.conf。
# ---------------------------------------------------------------------------
BOARD_MAPS: Dict[str, Dict[str, Any]] = {
    "MS-7D25": {
        "name": "MSI PRO Z690-A DDR4 (MS-7D25)",
        "chips": {
            "nct6687": {
                "in0": {"rail": "+12V", "scale": 12.0},
                "in1": {"rail": "+5V", "scale": 5.0},
                "in2": {"rail": "VCore", "scale": 1.0},
                "in3": {"rail": "VIN3", "scale": 1.0},
                "in4": {"rail": "DRAM", "scale": 2.0},
                "in5": {"rail": "CPU SA", "scale": 1.0},
                "in6": {"rail": "CPU AUX", "scale": 2.0},
                "in7": {"rail": "VIN7", "scale": 1.0},
                "in8": {"rail": "+3.3V", "scale": 1.0},
                "in9": {"rail": "NC1", "scale": 1.0},
                "in10": {"rail": "NC2", "scale": 1.0},
                "in11": {"rail": "unknown1", "scale": 1.0},
                "in12": {"rail": "unknown2", "scale": 1.0},
                "in13": {"rail": "unknown3", "scale": 1.0},
            }
        },
    },
    # 通用 NCT6687D 默认映射，仅作为没有板级配置时的参考。
    "GENERIC_NCT6687": {
        "name": "Generic NCT6687D default mapping",
        "chips": {
            "nct6687": {
                "in0": {"rail": "+12V", "scale": 12.0},
                "in1": {"rail": "+5V", "scale": 5.0},
                "in2": {"rail": "+3.3V", "scale": 1.0},
                "in4": {"rail": "VCore", "scale": 1.0},
                "in7": {"rail": "DRAM", "scale": 2.0},
                "in12": {"rail": "+3.3VSB", "scale": 1.0},
                "in13": {"rail": "VBAT", "scale": 1.0},
            }
        },
    },
}

# 主要供电轨及容差：(标称电压 V, 预警比例, 故障比例)
RAIL_SPECS: Dict[str, Tuple[float, float, float]] = {
    "+12V": (12.000, 0.05, 0.10),
    "+5V": (5.000, 0.05, 0.10),
    "+3.3V": (3.300, 0.05, 0.10),
    "+3.3VSB": (3.300, 0.05, 0.10),
    "+5VSB": (5.000, 0.05, 0.10),
    "VBAT": (3.000, 0.10, 0.15),
}

MAIN_RAILS = ["+12V", "+5V", "+3.3V", "+3.3VSB", "+5VSB", "VBAT"]

# 默认也显示的次级电压轨
EXTRA_RAILS = {
    "VCore",
    "VCCSA",
    "VCCIO",
    "CPU SA",
    "CPU AUX",
    "DRAM",
    "Chipset",
    "+1.8V",
    "VDDP",
}

COLOR = {
    "green": "\033[32m",
    "yellow": "\033[33m",
    "red": "\033[31m",
    "dim": "\033[2m",
    "bold": "\033[1m",
    "reset": "\033[0m",
}


@dataclass
class Reading:
    chip: str
    channel: str
    label: str
    rail: str
    mv: float
    suspect: bool = False
    scaled: bool = False
    alarm: bool = False
    note: str = ""

    @property
    def volts(self) -> float:
        return self.mv / 1000.0


@dataclass
class CpuStats:
    usage_percent: Optional[float] = None
    freq_mhz_avg: Optional[float] = None
    freq_mhz_min: Optional[float] = None
    freq_mhz_max: Optional[float] = None
    package_power_w: Optional[float] = None
    power_note: str = ""
    cores: List[Dict[str, Any]] = field(default_factory=list)


class CpuSampler:
    """采样 /proc/stat、cpufreq 和 Intel RAPL。"""

    def __init__(self, sample_seconds: float = 0.25, enable_power: bool = True):
        self.sample_seconds = max(0.10, float(sample_seconds))
        self.enable_power = enable_power
        self._last_stat: Optional[Dict[str, Tuple[int, int]]] = None
        self._last_stat_time: Optional[float] = None
        self._last_rapl: Optional[List[Tuple[float, float]]] = None
        self._rapl_dirs = self._find_rapl_dirs() if enable_power else []
        if not enable_power:
            self._rapl_error = "已通过 --no-power 禁用"
        elif not self._rapl_dirs:
            self._rapl_error = "未找到 Intel RAPL powercap 接口"
        else:
            self._rapl_error = ""

    @staticmethod
    def _find_rapl_dirs() -> List[Path]:
        root = Path("/sys/class/powercap")
        result: List[Path] = []
        if not root.is_dir():
            return result
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if not re.fullmatch(r"intel-rapl:\d+", entry.name):
                continue
            if read_text(entry / "name").startswith("package"):
                result.append(entry)
        return result

    @staticmethod
    def _read_stat() -> Dict[str, Tuple[int, int]]:
        snapshot: Dict[str, Tuple[int, int]] = {}
        try:
            lines = Path("/proc/stat").read_text(encoding="utf-8").splitlines()
        except OSError:
            return snapshot
        for line in lines:
            if not line.startswith("cpu"):
                continue
            parts = line.split()
            if len(parts) < 5:
                continue
            key = parts[0][3:] or "all"
            try:
                values = [int(x) for x in parts[1:]]
            except ValueError:
                continue
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            total = sum(values[:8])
            snapshot[key] = (total, idle)
        return snapshot

    def _read_rapl(self) -> Optional[List[Tuple[float, float]]]:
        if not self._rapl_dirs:
            return None
        values: List[Tuple[float, float]] = []
        for directory in self._rapl_dirs:
            energy_text = read_text(directory / "energy_uj")
            max_text = read_text(directory / "max_energy_range_uj")
            try:
                energy = float(energy_text)
                max_range = float(max_text) if max_text else 0.0
            except ValueError:
                self._rapl_error = (
                    "需要 root 读取 /sys/class/powercap/intel-rapl:0/energy_uj"
                )
                return None
            values.append((energy, max_range))
        return values

    @staticmethod
    def _calc_usage(
        prev: Dict[str, Tuple[int, int]],
        cur: Dict[str, Tuple[int, int]],
        key: str = "all",
    ) -> Optional[float]:
        if key not in prev or key not in cur:
            return None
        total0, idle0 = prev[key]
        total1, idle1 = cur[key]
        total = total1 - total0
        idle = idle1 - idle0
        if total <= 0:
            return None
        return max(0.0, min(100.0, (total - idle) * 100.0 / total))

    @staticmethod
    def _read_core_freq(cpu: str) -> Optional[float]:
        value = read_text(
            Path(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_cur_freq")
        )
        if not value:
            return None
        try:
            return float(value) / 1000.0
        except ValueError:
            return None

    def _core_usage(
        self,
        prev: Dict[str, Tuple[int, int]],
        cur: Dict[str, Tuple[int, int]],
    ) -> List[Dict[str, Any]]:
        cores: List[Dict[str, Any]] = []
        for key in sorted(
            cur,
            key=lambda k: (k != "all", int(k) if k.isdigit() else 9999),
        ):
            if key == "all":
                continue
            usage = self._calc_usage(prev, cur, key)
            freq = self._read_core_freq(key)
            cores.append(
                {
                    "cpu": int(key) if key.isdigit() else key,
                    "usage_percent": round(usage, 1) if usage is not None else None,
                    "freq_mhz": round(freq, 1) if freq is not None else None,
                }
            )
        return cores

    @staticmethod
    def _read_freqs() -> Tuple[Optional[float], Optional[float], Optional[float]]:
        freqs: List[float] = []
        base = Path("/sys/devices/system/cpu")
        for cpu in sorted(base.glob("cpu[0-9]*"), key=lambda p: int(p.name[3:])):
            freq = CpuSampler._read_core_freq(cpu.name[3:])
            if freq is not None:
                freqs.append(freq)
        if not freqs:
            try:
                for line in Path("/proc/cpuinfo").read_text(
                    encoding="utf-8"
                ).splitlines():
                    if line.startswith("cpu MHz"):
                        try:
                            freqs.append(float(line.split(":", 1)[1]))
                        except ValueError:
                            pass
            except OSError:
                pass
        if not freqs:
            return None, None, None
        return min(freqs), sum(freqs) / len(freqs), max(freqs)

    @staticmethod
    def _calc_power(
        prev: Optional[List[Tuple[float, float]]],
        cur: Optional[List[Tuple[float, float]]],
        elapsed: float,
    ) -> Optional[float]:
        if not prev or not cur or elapsed <= 0:
            return None
        total_uj = 0.0
        for (energy0, max0), (energy1, max1) in zip(prev, cur):
            delta = energy1 - energy0
            if delta < 0:
                delta += max1 or max0 or 0.0
            total_uj += max(0.0, delta)
        return total_uj / elapsed / 1_000_000.0

    def sample(self) -> CpuStats:
        now = time.monotonic()
        stat = self._read_stat()
        rapl = self._read_rapl() if self._rapl_dirs else None

        if self._last_stat is None:
            # 第一次采样：睡一个短窗口，才能算出 CPU 使用率和 RAPL 功率
            time.sleep(self.sample_seconds)
            now2 = time.monotonic()
            stat2 = self._read_stat()
            rapl2 = self._read_rapl() if self._rapl_dirs else None
            usage = self._calc_usage(stat, stat2)
            cores = self._core_usage(stat, stat2)
            elapsed = now2 - now
            power = self._calc_power(rapl, rapl2, elapsed) if rapl and rapl2 else None
            self._last_stat = stat2
            self._last_stat_time = now2
            self._last_rapl = rapl2
        else:
            elapsed = now - (self._last_stat_time or now)
            if elapsed < 0.05:
                time.sleep(0.05)
                now = time.monotonic()
                stat = self._read_stat()
                rapl = self._read_rapl() if self._rapl_dirs else None
                elapsed = now - (self._last_stat_time or now)
            usage = self._calc_usage(self._last_stat, stat)
            cores = self._core_usage(self._last_stat, stat)
            power = (
                self._calc_power(self._last_rapl, rapl, elapsed)
                if self._last_rapl and rapl
                else None
            )
            self._last_stat = stat
            self._last_stat_time = now
            self._last_rapl = rapl

        freq_min, freq_avg, freq_max = self._read_freqs()
        note = ""
        if power is None:
            note = self._rapl_error or "CPU 功耗不可用"
        return CpuStats(
            usage_percent=round(usage, 1) if usage is not None else None,
            freq_mhz_avg=round(freq_avg, 1) if freq_avg is not None else None,
            freq_mhz_min=round(freq_min, 1) if freq_min is not None else None,
            freq_mhz_max=round(freq_max, 1) if freq_max is not None else None,
            package_power_w=round(power, 2) if power is not None else None,
            power_note=note,
            cores=cores,
        )


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def read_number(path: Path) -> Optional[float]:
    text = read_text(path)
    if not text:
        return None
    try:
        # hwmon 有时会返回科学计数法或带符号整数
        return float(text)
    except ValueError:
        return None


def board_name() -> str:
    for name in ("board_name", "product_name"):
        value = read_text(DMI / name)
        if value:
            return value
    return "unknown"


def find_board_map(config_path: Optional[Path]) -> Optional[Dict[str, Any]]:
    """根据 DMI 板名选择内置映射，并合并用户配置。"""
    dmi_board = board_name()
    chosen: Optional[Dict[str, Any]] = None
    for key, value in BOARD_MAPS.items():
        if key != "GENERIC_NCT6687" and key in dmi_board:
            chosen = value
            break
    if chosen is None:
        # 有些 MSI 主板 board_name 是 “PRO Z690-A DDR4(MS-7D25)”
        for key, value in BOARD_MAPS.items():
            if key != "GENERIC_NCT6687" and key in dmi_board.replace(" ", ""):
                chosen = value
                break

    if config_path:
        try:
            user = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"警告: 无法读取配置 {config_path}: {exc}", file=sys.stderr)
            user = None
        if isinstance(user, dict):
            # 支持两种格式：
            #   {"chips": {"nct6687": {...}}}
            #   {"MS-7D25": {"chips": {...}}}
            if "chips" in user:
                user_chips = user["chips"]
            else:
                user_chips = {}
                for key, value in user.items():
                    if key in dmi_board and isinstance(value, dict) and "chips" in value:
                        user_chips = value["chips"]
                        break
            if user_chips:
                if chosen is None:
                    chosen = {"name": user.get("name", "user config"), "chips": {}}
                merged = json.loads(json.dumps(chosen))
                merged.setdefault("chips", {})
                for chip, channels in user_chips.items():
                    merged["chips"].setdefault(chip, {}).update(channels)
                chosen = merged
    return chosen


def canonical_rail(label: str) -> str:
    """把各种传感器标签归一化为常见供电轨名称。"""
    s = label.strip()
    low = re.sub(r"\s+", " ", s.lower())

    # 先判断 standby / battery，避免被 5V、3.3V 规则抢先匹配
    if re.search(r"(^|\W)5\s*v\s*sb($|\W)|5vsb|5v standby|5v_standby", low):
        return "+5VSB"
    if re.search(r"vbat|battery|cmos", low):
        return "VBAT"
    if "3.3" in low or "3v3" in low or re.search(r"(^|\W)3\s*v($|\W)", low):
        if "sb" in low or "standby" in low or "vsb" in low:
            return "+3.3VSB"
        return "+3.3V"
    if re.search(r"\+?12\s*v($|\W)|vin0$", low):
        return "+12V"
    if re.search(r"\+?5\s*v($|\W)|vin1$", low):
        return "+5V"
    if "vcore" in low:
        return "VCore"
    if "vccsa" in low or "cpu sa" in low or "system agent" in low:
        return "VCCSA"
    if "vccio" in low or "cpu aux" in low or "cpu i/o" in low or "vddio" in low:
        return "VCCIO"
    if "dram" in low or "vdimm" in low or "ddr" in low:
        return "DRAM"
    if "chipset" in low:
        return "Chipset"
    if "1.8" in low or "1p8" in low:
        return "+1.8V"
    if "vddp" in low:
        return "VDDP"
    if "avsb" in low:
        return "+3.3VSB"
    return s


def heuristic_rail(mv: float) -> Optional[str]:
    """没有标签时按典型电压猜测供电轨；只用于提示，不作为精确结论。"""
    if 10800 <= mv <= 13200:
        return "+12V"
    if 4500 <= mv <= 5500:
        return "+5V"
    if 3000 <= mv <= 3600:
        return "+3.3V"
    if 1700 <= mv <= 1900:
        return "+1.8V"
    return None


def sensors_json() -> Dict[Tuple[str, str], Tuple[str, float]]:
    """读取 sensors -j，返回 {(chip_prefix, channel): (label, mV)}。"""
    if not shutil.which("sensors"):
        return {}
    try:
        proc = subprocess.run(
            ["sensors", "-j"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        data = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return {}

    result: Dict[Tuple[str, str], Tuple[str, float]] = {}
    if not isinstance(data, dict):
        return result
    for chip_key, attrs in data.items():
        if not isinstance(attrs, dict):
            continue
        prefix = chip_key.split("-", 1)[0]
        labels: Dict[str, str] = {}
        for key, value in attrs.items():
            m = re.fullmatch(r"(in\d+)_label", key)
            if m and isinstance(value, str):
                labels[m.group(1)] = value
        for key, value in attrs.items():
            m = re.fullmatch(r"(in\d+)_input", key)
            if not m:
                continue
            try:
                mv = float(value) * 1000.0
            except (TypeError, ValueError):
                continue
            ch = m.group(1)
            result[(prefix, ch)] = (labels.get(ch, ch), mv)
    return result


def collect_hwmon(
    bmap: Optional[Dict[str, Any]],
    sens: Dict[Tuple[str, str], Tuple[str, float]],
) -> List[Reading]:
    readings: List[Reading] = []
    if not HWMON.is_dir():
        return readings

    def sort_key(p: Path) -> Tuple[int, str]:
        m = re.fullmatch(r"hwmon(\d+)", p.name)
        return (int(m.group(1)) if m else 9999, p.name)

    for directory in sorted(HWMON.glob("hwmon*"), key=sort_key):
        chip = read_text(directory / "name") or directory.name
        chip_map: Dict[str, Any] = {}
        if bmap:
            chip_map = bmap.get("chips", {}).get(chip, {})
        for input_path in sorted(directory.glob("in*_input")):
            m = re.fullmatch(r"in(\d+)_input", input_path.name)
            if not m:
                continue
            channel = f"in{m.group(1)}"
            raw_mv = read_number(input_path)
            if raw_mv is None:
                continue
            label = read_text(directory / f"{channel}_label") or channel

            alarm = False
            for alarm_name in (f"{channel}_alarm", f"{channel}_crit_alarm"):
                value = read_text(directory / alarm_name)
                if value in ("1", "true", "yes"):
                    alarm = True

            manual_like = bool(re.fullmatch(r"in\d+", label))
            note = ""
            scaled = False
            suspect = False

            if manual_like and channel in chip_map:
                spec = chip_map[channel]
                rail = str(spec.get("rail", label))
                scale = float(spec.get("scale", 1.0))
                mv = raw_mv * scale
                scaled = scale != 1.0
                if scaled:
                    note = f"x{scale:g}"
            elif not manual_like:
                # 驱动已经按自己的映射换算过，直接使用
                rail = canonical_rail(label)
                mv = raw_mv
            else:
                # manual 模式但没有板级映射时，尝试用 sensors -j 的标签/换算结果
                key = (chip.split("-", 1)[0], channel)
                if key in sens:
                    s_label, s_mv = sens[key]
                    if not re.fullmatch(r"in\d+", s_label):
                        rail = canonical_rail(s_label)
                        mv = s_mv
                        note = "sensors"
                    else:
                        rail = label
                        mv = raw_mv
                else:
                    rail = label
                    mv = raw_mv

                if re.fullmatch(r"in\d+", rail):
                    guess = heuristic_rail(mv)
                    if guess:
                        rail = guess
                        suspect = True
                        note = "guess"

            readings.append(
                Reading(
                    chip=chip,
                    channel=channel,
                    label=label,
                    rail=rail,
                    mv=mv,
                    suspect=suspect,
                    scaled=scaled,
                    alarm=alarm,
                    note=note,
                )
            )
    return readings


def collect_ipmi() -> List[Reading]:
    """服务器 BMC 上常见的 12V/5V/3.3V 传感器。"""
    if not (Path("/dev/ipmi0").exists() or Path("/dev/ipmi/0").exists()
            or Path("/sys/class/ipmi").exists()):
        return []
    if not shutil.which("ipmitool"):
        return []
    try:
        proc = subprocess.run(
            ["ipmitool", "sensor"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []

    result: List[Reading] = []
    for index, line in enumerate(proc.stdout.splitlines()):
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 2:
            continue
        name, value = parts[0], parts[1]
        unit = parts[2].lower() if len(parts) > 2 else ""
        if not any(token in name.lower() for token in ("12v", "5v", "3.3v", "3v3", "vbat")):
            continue
        if "volt" not in unit and "v" not in unit:
            continue
        try:
            mv = float(value) * 1000.0
        except ValueError:
            continue
        rail = canonical_rail(name)
        result.append(
            Reading(
                chip="ipmi-bmc",
                channel=f"sensor{index}",
                label=name,
                rail=rail,
                mv=mv,
                note="ipmi",
            )
        )
    return result


def status_for(rail: str, mv: float) -> Tuple[str, str]:
    spec = RAIL_SPECS.get(rail)
    if not spec:
        return "—", ""
    nominal, warn, fail = spec
    if nominal <= 0:
        return "—", ""
    volts = mv / 1000.0
    delta = abs(volts - nominal) / nominal
    if delta <= warn:
        return "OK", "green"
    if delta <= fail:
        return "WARN", "yellow"
    return "FAIL", "red"


def range_for(rail: str) -> str:
    spec = RAIL_SPECS.get(rail)
    if not spec:
        return "—"
    nominal, warn, _ = spec
    return f"{nominal * (1 - warn):.2f}-{nominal * (1 + warn):.2f}"


def colorize(text: str, color: str, enabled: bool) -> str:
    if not enabled or not color:
        return text
    return f"{COLOR.get(color, '')}{text}{COLOR['reset']}"


def selected_readings(readings: Iterable[Reading], show_all: bool) -> List[Reading]:
    main_order = {rail: i for i, rail in enumerate(MAIN_RAILS)}
    result = []
    for reading in readings:
        if show_all or reading.rail in MAIN_RAILS or reading.rail in EXTRA_RAILS:
            result.append(reading)
    result.sort(
        key=lambda r: (
            main_order.get(r.rail, 100),
            r.rail,
            r.chip,
            r.channel,
        )
    )
    return result


def print_table(readings: List[Reading], show_all: bool, use_color: bool) -> None:
    rows = selected_readings(readings, show_all)
    if not rows:
        return

    chip_w = max(18, min(28, max(len(r.chip) for r in rows)))
    rail_w = max(10, min(16, max(len(r.rail) for r in rows)))
    header = (
        f"{'CHIP':<{chip_w}}  {'CH':<5}  {'RAIL':<{rail_w}}  "
        f"{'VOLTAGE':>9}  {'RANGE(±5%)':<13}  {'STATUS':<6}  NOTE"
    )
    print(header)
    print("-" * len(header))
    for r in rows:
        status, color = status_for(r.rail, r.mv)
        if r.alarm:
            status, color = "ALARM", "red"
        note = r.note
        if r.suspect:
            note = (note + " guessed").strip()
        print(
            f"{r.chip:<{chip_w}}  {r.channel:<5}  {r.rail:<{rail_w}}  "
            f"{r.volts:>8.3f} V  {range_for(r.rail):<13}  "
            f"{colorize(f'{status:<6}', color, use_color)}  {note}"
        )


def print_cpu(stats: CpuStats, use_color: bool) -> None:
    parts: List[str] = []
    if stats.usage_percent is not None:
        parts.append(f"使用率 {stats.usage_percent:.1f}%")
    if stats.freq_mhz_avg is not None:
        freq = f"频率 {stats.freq_mhz_avg / 1000.0:.2f} GHz"
        if (
            stats.freq_mhz_max is not None
            and stats.freq_mhz_max - stats.freq_mhz_avg > 50
        ):
            freq += f"（最高 {stats.freq_mhz_max / 1000.0:.2f} GHz）"
        parts.append(freq)
    if stats.package_power_w is not None:
        parts.append(f"封装功耗 {stats.package_power_w:.1f} W")
    else:
        parts.append("封装功耗 N/A")

    print(colorize("CPU", "bold", use_color) + "  " + "   ".join(parts))
    if stats.package_power_w is None and stats.power_note:
        print(colorize(f"      {stats.power_note}", "dim", use_color))


def summarize(readings: List[Reading], use_color: bool) -> List[str]:
    missing = []
    found = {}
    for r in readings:
        if r.rail in MAIN_RAILS and r.rail not in found:
            found[r.rail] = r
    for rail in MAIN_RAILS:
        if rail not in found:
            missing.append(rail)

    parts = []
    for rail in MAIN_RAILS:
        if rail in found:
            r = found[rail]
            status, color = status_for(rail, r.mv)
            parts.append(f"{rail}={r.volts:.3f}V/{colorize(status, color, use_color)}")
    if parts:
        print()
        print("主要供电轨: " + "  ".join(parts))
    return missing


def print_missing_hint(missing: List[str], readings: List[Reading], show_all: bool) -> None:
    main_found = [r for r in readings if r.rail in MAIN_RAILS]
    if main_found:
        return

    chips = []
    if HWMON.is_dir():
        for directory in sorted(HWMON.glob("hwmon*")):
            name = read_text(directory / "name")
            if name:
                chips.append(name)
    dmi_board = board_name()
    print()
    print("[!] 没有发现 +12V / +5V / +3.3V 电压通道。")
    if chips:
        print("    当前 hwmon 芯片: " + ", ".join(chips))
    print(f"    主板: {dmi_board}")
    if "MS-7D25" in dmi_board or "PRO Z690-A" in dmi_board:
        print("    这台机器的 Super I/O 是 Nuvoton NCT6687D-M，需要加载 nct6687 驱动：")
        print("        sudo ./setup_nct6687.sh")
    else:
        print("    桌面主板通常需要加载 Super I/O 驱动（nct6687 / nct6775 / it87 等）。")
    print("    服务器请安装 ipmitool 并确认 /dev/ipmi0 存在。")
    print("    笔记本通常不暴露 12V/5V/3.3V，只能读电池/AC 或使用外接测量。")
    if readings and not show_all:
        print("    可加 --all 查看所有已发现的电压通道。")


def collect_all(
    bmap: Optional[Dict[str, Any]],
    include_ipmi: bool = True,
) -> List[Reading]:
    sens = sensors_json()
    readings = collect_hwmon(bmap, sens)
    if include_ipmi:
        readings.extend(collect_ipmi())
    return readings


def as_json(
    readings: List[Reading],
    bmap: Optional[Dict[str, Any]],
    show_all: bool,
    cpu: Optional[CpuStats] = None,
) -> str:
    rows = selected_readings(readings, show_all)
    payload = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "board": board_name(),
        "board_map": bmap.get("name") if bmap else None,
        "kernel": os.uname().release,
        "cpu": asdict(cpu) if cpu else None,
        "readings": [],
        "missing_main_rails": [
            rail for rail in MAIN_RAILS
            if not any(r.rail == rail for r in readings)
        ],
    }
    for r in rows:
        status, _ = status_for(r.rail, r.mv)
        item = asdict(r)
        item["voltage_v"] = round(r.volts, 4)
        item["status"] = status
        payload["readings"].append(item)
    return json.dumps(payload, ensure_ascii=False, indent=2)


def print_header(bmap: Optional[Dict[str, Any]]) -> None:
    print()
    print(f"PC 供电电压 — {board_name()}")
    print(f"内核 {os.uname().release}    时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
    if bmap:
        print(f"板级映射: {bmap.get('name', 'unknown')}")
    print()


def run_once(
    args: argparse.Namespace,
    bmap: Optional[Dict[str, Any]],
    use_color: bool,
    sampler: Optional[CpuSampler] = None,
) -> int:
    readings = collect_all(bmap, include_ipmi=not args.no_ipmi)
    cpu = sampler.sample() if sampler is not None else None
    if args.json:
        print(as_json(readings, bmap, args.all, cpu))
        return 0

    print_header(bmap)
    if cpu is not None:
        print_cpu(cpu, use_color)
        print()
    print_table(readings, args.all, use_color)
    missing = summarize(readings, use_color)
    print_missing_hint(missing, readings, args.all)

    if missing and any(r.rail in MAIN_RAILS for r in readings):
        print()
        print("未发现的主要供电轨: " + ", ".join(missing))
        print("提示: 部分主板/电源只布线了部分采样通道，缺失不一定代表故障。")

    print()
    print("注: 读数来自主板 Super I/O 分压采样，非 PSU 输出端精确值；")
    print("    精度通常 ±2%~±5%，不能反映电流、纹波或 PSU 负载能力。")

    # 返回码：0 正常；3 有 FAIL；2 没找到主要供电轨
    if not any(r.rail in MAIN_RAILS for r in readings):
        return 2
    if any(status_for(r.rail, r.mv)[0] == "FAIL" for r in readings if r.rail in RAIL_SPECS):
        return 3
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="读取 Linux 下 PC 主板/PSU 的 12V、5V、3.3V 等电压传感器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python3 psu_voltage.py\n"
            "  python3 psu_voltage.py --all\n"
            "  python3 psu_voltage.py --watch 2\n"
            "  python3 psu_voltage.py --json\n"
            "  python3 psu_voltage.py --config psu_rails.json\n"
        ),
    )
    parser.add_argument(
        "--watch", "-w", nargs="?", const=2.0, type=float, metavar="SEC",
        help="持续刷新，默认 2 秒",
    )
    parser.add_argument(
        "--interval", type=float, default=None, metavar="SEC",
        help="配合 --watch 的刷新间隔",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument(
        "--all", "--raw", dest="all", action="store_true",
        help="显示所有电压通道（包括未识别/未接线通道）",
    )
    parser.add_argument(
        "--config", type=Path, metavar="FILE",
        help="额外的板级通道映射 JSON",
    )
    parser.add_argument("--no-ipmi", action="store_true", help="不查询 IPMI/BMC")
    parser.add_argument("--no-color", action="store_true", help="禁用颜色")
    parser.add_argument(
        "--no-cpu", action="store_true",
        help="不显示 CPU 使用率/频率/功耗",
    )
    parser.add_argument(
        "--no-power", action="store_true",
        help="不读取 CPU 封装功耗（Intel RAPL 需要 root 权限）",
    )
    parser.add_argument(
        "--cpu-sample", type=float, default=0.25, metavar="SEC",
        help="单次采样 CPU 使用率的窗口，默认 0.25 秒",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    bmap = find_board_map(args.config)
    use_color = (not args.no_color) and sys.stdout.isatty()
    sampler = None
    if not args.no_cpu:
        sampler = CpuSampler(
            sample_seconds=args.cpu_sample,
            enable_power=not args.no_power,
        )

    if args.watch is None and args.interval is not None:
        args.watch = args.interval
        args.interval = None

    if args.watch is None:
        return run_once(args, bmap, use_color, sampler)

    interval = args.interval if args.interval is not None else args.watch
    interval = max(0.2, float(interval))
    try:
        while True:
            if not args.json and use_color and sys.stdout.isatty():
                print("\033[H\033[2J", end="")
            code = run_once(args, bmap, use_color, sampler)
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        print()
        return 0


if __name__ == "__main__":
    sys.exit(main())
