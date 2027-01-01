#!/usr/bin/env python3
"""GPU temperature guard.

First run (no config.json): discover GPU temperature sensors and fans,
write config.json with a 3-point fan curve template (primary sensor TBD)
and a fan_ignore list (GPU fans ignored by default), then exit.

Second run (valid config): run in the system tray. The tray icon shows
the selected primary GPU temperature sensor and changes colour:
green below the second curve point, yellow between the second and third
points, red at/above the third point. Right-click offers only Exit.

Fan control (motherboard fans only; ignored fans are never touched):
  temp < point 1            -> motherboard auto control (override released)
  point 1 <= temp < point 2 -> override to point 1 fan_percent
  point 2 <= temp < point 3 -> override to point 2 fan_percent
  temp >= point 3          -> 100%

Live temperature: nvidia-smi when available. Fan overrides are applied
through FanControl's userConfig.json (ManualControl) when FanControl is
not running; otherwise the guard logs the desired override (dry-run)
instead of pretending to control hardware it cannot reach.
"""

import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
FANCONTROL_CONFIG = r"C:\Program Files (x86)\FanControl\Configurations\userConfig.json"

# ---------------------------------------------------------------- discovery

def discover_fancontrol():
    """Parse FanControl userConfig.json: real fans and GPU temp sources."""
    sensors, fans = [], []
    if not os.path.isfile(FANCONTROL_CONFIG):
        return sensors, fans
    try:
        with open(FANCONTROL_CONFIG, encoding="utf-8") as fh:
            data = json.load(fh)
        fc = data.get("FanControl", {})
        gpu_names = discover_wmi_gpus()
        discrete = [n for n in gpu_names if any(k in n for k in ("RX", "GTX", "RTX"))]
        gpu_name = discrete[-1] if discrete else (gpu_names[-1] if gpu_names else None)
        for curve in fc.get("FanCurves", []):
            src = curve.get("SelectedTempSource") or {}
            ident = src.get("Identifier")
            if ident and ident.startswith("/gpu"):
                sensors.append({
                    "name": gpu_name or (curve.get("Name") or ident),
                    "identifier": ident,
                    "source": "FanControl",
                })
        for ctrl in fc.get("Controls", []):
            name = ctrl.get("NickName") or ctrl.get("Identifier") or "Fan"
            ident = ctrl.get("Identifier") or ""
            if ident.startswith("/gpu") or "gpu" in name.lower():
                continue  # GPU fan controls are ignored entirely
            fans.append({"name": name, "identifier": ident})
    except Exception as exc:
        print(f"[discovery] FanControl config unreadable: {exc}")
    return sensors, fans


def discover_nvidia():
    exe = shutil.which("nvidia-smi")
    if not exe:
        for cand in (r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
                     r"C:\Program Files\NVIDIA Corporation\NSI\nvidia-smi.exe"):
            if os.path.isfile(cand):
                exe = cand
                break
    if not exe:
        return [], []
    try:
        out = subprocess.run(
            [exe, "--query-gpu=name,temperature.gpu,fan.speed",
             "--format=csv,noheader"], capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return [], []
        sensors, fans = [], []
        for line in out.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3 and parts[1] != "N/A":
                sensors.append({"name": f"{parts[0]} GPU temperature",
                               "identifier": "nvidia-smi:temperature.gpu",
                               "source": "nvidia-smi"})
                pass  # GPU fan controls are ignored entirely
        return sensors, fans
    except Exception as exc:
        print(f"[discovery] nvidia-smi failed: {exc}")
        return [], []


def discover_wmi_gpus():
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name"],
            capture_output=True, text=True, timeout=15)
        return [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


def discover():
    sensors, fans = discover_fancontrol()
    n_sensors, n_fans = discover_nvidia()
    for s in n_sensors:
        if s["identifier"] not in {x["identifier"] for x in sensors}:
            sensors.append(s)
    for f in n_fans:
        if f["identifier"] not in {x["identifier"] for x in fans}:
            fans.append(f)
    if not sensors:
        for name in discover_wmi_gpus():
            sensors.append({"name": f"{name} (temperature source TBD)",
                           "identifier": "TBD", "source": "WMI"})
    return sensors, fans


def write_init_config():
    sensors, fans = discover()
    config = {
        "primary_sensor": "TBD (use a GPU name from gpu_sensors)",
        "curve": [
            {"temp_c": 55, "fan_percent": 30},
            {"temp_c": 65, "fan_percent": 60},
            {"temp_c": 80, "fan_percent": 100},
        ],
        "fan_ignore": ["TBD (example fan name)"],
        "gpu_sensors": sensors,
        "fans": fans,
        "poll_interval_seconds": 2,
        "backend": "fancontrol",
    }
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
    print(f"Wrote {CONFIG_PATH}")
    print(f"Discovered {len(sensors)} GPU temperature sensor(s), {len(fans)} fan(s).")
    print("Edit config.json: set primary_sensor to a GPU name from gpu_sensors,")
    print("adjust the 3-point curve, and replace the fan_ignore dummy with real fan names.")
    print("Run again to start the tray guard.")
    return 0


# ---------------------------------------------------------------- validation

def validate(config):
    errors = []
    sensors = config.get("gpu_sensors", [])
    fans = config.get("fans", [])
    primary = config.get("primary_sensor")
    if not primary or "TBD" in str(primary):
        errors.append("primary_sensor is still a dummy - pick a GPU name from gpu_sensors")
    elif primary not in {s["identifier"] for s in sensors} and \
            primary not in {s["name"] for s in sensors}:
        errors.append(f"primary_sensor {primary!r} is not in gpu_sensors")
    curve = config.get("curve", [])
    if len(curve) != 3:
        errors.append("curve must have exactly 3 points")
    else:
        temps = [p.get("temp_c") for p in curve]
        pcts = [p.get("fan_percent") for p in curve]
        if any(not isinstance(t, (int, float)) for t in temps):
            errors.append("curve temps must be numbers")
        elif temps != sorted(temps) or len(set(temps)) != 3:
            errors.append("curve temps must be strictly ascending")
        if any(not isinstance(p, (int, float)) or not 0 <= p <= 100 for p in pcts):
            errors.append("curve fan_percent values must be 0-100")
        elif pcts[-1] != 100:
            errors.append("third curve point must be 100%")
    known = {f["name"] for f in fans} | {f["identifier"] for f in fans}
    for entry in config.get("fan_ignore", []):
        if entry not in known:
            errors.append(f"fan_ignore entry {entry!r} is not a discovered fan")
    if not isinstance(config.get("poll_interval_seconds"), (int, float)) or \
            config["poll_interval_seconds"] <= 0:
        errors.append("poll_interval_seconds must be a positive number")
    return errors


# ---------------------------------------------------------------- live reading

def read_primary_temp(config):
    """Return (temp_c, source) or (None, reason)."""
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            out = subprocess.run(
                [exe, "--query-gpu=temperature.gpu", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip() not in ("", "N/A"):
                return float(out.stdout.strip()), "nvidia-smi"
        except Exception as exc:
            return None, f"nvidia-smi failed: {exc}"
    return None, "no live temperature backend (nvidia-smi not found; " \
                 "AMD sensors need LibreHardwareMonitor, which is not loadable here)"


def fancontrol_running():
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process FanControl* -ErrorAction SilentlyContinue | Measure-Object | Select-Object -ExpandProperty Count"],
            capture_output=True, text=True, timeout=15)
        return out.stdout.strip() not in ("", "0")
    except Exception:
        return False


def apply_override(config, percent):
    """percent=None releases override (motherboard auto)."""
    controlled = [f for f in config.get("fans", [])
                  if f["name"] not in config.get("fan_ignore", [])
                  and f["identifier"] not in config.get("fan_ignore", [])]
    if not controlled:
        print("[guard] no motherboard fans to control (all ignored)")
        return
    if not os.path.isfile(FANCONTROL_CONFIG):
        print(f"[guard] dry-run: FanControl config missing; desired override={percent}")
        return
    if fancontrol_running():
        print(f"[guard] dry-run: FanControl is running; desired override={percent} "
              "(not applied)")
        return
    try:
        with open(FANCONTROL_CONFIG, encoding="utf-8") as fh:
            data = json.load(fh)
        names = {f["name"] for f in controlled}
        for ctrl in data.get("FanControl", {}).get("Controls", []):
            if ctrl.get("NickName") in names:
                if percent is None:
                    ctrl["ManualControl"] = False
                else:
                    ctrl["ManualControl"] = True
                    ctrl["ManualControlValue"] = percent
        with open(FANCONTROL_CONFIG, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        print(f"[guard] FanControl config updated: override={percent}")
    except Exception as exc:
        print(f"[guard] failed to write FanControl config: {exc}")


def decide(config, temp):
    curve = config["curve"]
    if temp < curve[0]["temp_c"]:
        return None, "green"
    if temp < curve[1]["temp_c"]:
        return curve[0]["fan_percent"], "green"
    if temp < curve[2]["temp_c"]:
        return curve[1]["fan_percent"], "yellow"
    return 100, "red"


# ---------------------------------------------------------------- tray icon

def make_icon_path(colour, label):
    from PIL import Image, ImageDraw, ImageFont
    colours = {"green": (0x2e, 0xcc, 0x3a), "yellow": (0xd9, 0xbf, 0x1a),
               "red": (0xcc, 0x2e, 0x2e), "grey": (0x88, 0x88, 0x88)}
    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((1, 1, 31, 31), fill=colours[colour], outline=(255, 255, 255))
    try:
        font = ImageFont.load_default()
    except Exception:
        font = None
    d.text((16, 16), label, fill=(255, 255, 255), anchor="mm", font=font)
    safe = "".join(c if c.isalnum() else "_" for c in label)
    path = os.path.join(BASE_DIR, f"_tray_{colour}_{safe}.ico")
    img.save(path, format="ICO", sizes=[(32, 32)])
    return path


class Tray:
    def __init__(self):
        self.user32 = ctypes.windll.user32
        self.hwnd = self._make_window()
        self.hicon = None
        self.state = None
        self.stop = threading.Event()

    def _make_window(self):
        WNDCLASS = ctypes.Structure
        class WNDCLASS(ctypes.Structure):
            _fields_ = [("style", wintypes.DWORD), ("lpfnWndProc", ctypes.c_void_p),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                        ("hCursor", wintypes.HCURSOR), ("hbrBackground", wintypes.HBRUSH),
                        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]
        def wndproc(h, msg, w, l):
            if msg == 0x0204:  # WM_RBUTTONUP
                self._show_menu()
            return 0
        cb = ctypes.WINFUNCTYPE(ctypes.c_long, wintypes.HWND, wintypes.UINT,
                                wintypes.WPARAM, wintypes.LPARAM)(wndproc)
        self._cb = cb
        wc = WNDCLASS(0, ctypes.cast(cb, ctypes.c_void_p), 0, 0, 0, 0, 0, 0,
                      None, "GpuTempGuardWindow")
        self.user32.RegisterClassW(ctypes.byref(wc))
        return self.user32.CreateWindowExW(0, "GpuTempGuardWindow", "GPU Temp Guard",
                                          0, 0, 0, 0, 0, 0, 0, 0, None)

    def _notify(self, command, icon=None, tooltip=""):
        class NOTIFYICONDATA(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND),
                        ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
                        ("uMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                        ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD),
                        ("dwItem", wintypes.DWORD), ("hBalloon", wintypes.HWND),
                        ("szInfo", wintypes.WCHAR * 256), ("szInfoTitle", wintypes.WCHAR * 64),
                        ("dwInfoFlags", wintypes.DWORD)]
        nid = NOTIFYICONDATA(ctypes.sizeof(NOTIFYICONDATA), self.hwnd, 1,
                             0x4 if icon else 0, 0, icon or 0, tooltip, 0, 0, 0,
                             "", "", 0)
        ctypes.windll.shell32.Shell_NotifyIconW(command, ctypes.byref(nid))

    def set_icon(self, colour, label, tooltip):
        if (colour, label) == self.state:
            return
        self.state = (colour, label)
        path = make_icon_path(colour, label)
        hicon = self.user32.LoadImageW(0, path, 0x3, 32, 32, 0x10)
        if not hicon:
            return
        old = self.hicon
        self.hicon = hicon
        self._notify(2 if old else 1, hicon, tooltip)  # MODIFY / ADD
        if old:
            self.user32.DestroyIcon(old)

    def _show_menu(self):
        menu = self.user32.CreatePopupMenu()
        self.user32.AppendMenuW(menu, 0x400, 1, "Exit")
        self.user32.SetForegroundWindow(self.hwnd)
        px, py = ctypes.c_int(), ctypes.c_int()
        self.user32.GetCursorPos(ctypes.byref(px), ctypes.byref(py))
        self.user32.TrackPopupMenu(menu, 0x0, px.value, py.value, 0, self.hwnd, None)
        self.user32.DestroyMenu(menu)
        self.stop.set()

    def run(self):
        self._notify(1, None, "GPU Temp Guard")
        while not self.stop.is_set():
            msg = wintypes.MSG()
            if self.user32.PeekMessageW(ctypes.byref(msg), 0, 0, 0xFFFFFFFF, 0):
                self.user32.TranslateMessage(ctypes.byref(msg))
                self.user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.05)
        if self.hicon:
            self.user32.DestroyIcon(self.hicon)
        self._notify(4)  # NIM_DELETE


def run_guard(config):
    tray = Tray()
    last_override = object()

    def poll():
        while not tray.stop.is_set():
            temp, source = read_primary_temp(config)
            if temp is None:
                print(f"[guard] no live reading: {source}")
                tray.set_icon("grey", "?", f"GPU Temp Guard - {source}")
            else:
                percent, colour = decide(config, temp)
                tray.set_icon(colour, str(int(temp)),
                              f"{config['primary_sensor']}: {temp:.0f}°C")
                if percent != last_override:
                    apply_override(config, percent)
                    last_override = percent
            time.sleep(config["poll_interval_seconds"])

    threading.Thread(target=poll, daemon=True).start()
    tray.run()
    print("[guard] stopped")


def main():
    if not os.path.isfile(CONFIG_PATH):
        return write_init_config()
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            config = json.load(fh)
    except Exception as exc:
        print(f"config.json unreadable: {exc}")
        return 1
    errors = validate(config)
    if errors:
        print("Invalid config - tray not started:")
        for e in errors:
            print(f"  - {e}")
        return 1
    run_guard(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
