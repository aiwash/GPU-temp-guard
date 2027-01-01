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

Live temperature: LibreHardwareMonitorLib via pythonnet (coreclr) when
available, falling back to nvidia-smi. Fan overrides are applied through
FanControl's userConfig.json (ManualControl) when FanControl is not
running; otherwise the guard logs the desired override (dry-run) instead
of pretending to control hardware it cannot reach.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import win32api
import win32con
import win32gui
import winerror

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
FANCONTROL_CONFIG = r"C:\Program Files (x86)\FanControl\Configurations\userConfig.json"
LHM_FOLDER = r"C:\Program Files (x86)\FanControl"
LHM_RUNTIME_CONFIG = r"C:\Program Files (x86)\FanControl\Configurations\FanControl.Service.runtimeconfig.json"
_lhm_computer = None  # persistent LHM session for live readings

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
        # GPU temperature sensors only (never fan controls): TemperatureSensors
        # entries plus the temperature source of each fan curve.
        seen = set()
        for entry in fc.get("TemperatureSensors", []):
            ident = entry.get("Identifier") or ""
            if ident.startswith("/gpu") and "/temperature/" in ident and ident not in seen:
                seen.add(ident)
                sensors.append({
                    "name": entry.get("NickName") or gpu_name or ident,
                    "identifier": ident,
                    "type": "temperature",
                    "source": "FanControl TemperatureSensors",
                })
        for curve in fc.get("FanCurves", []):
            src = curve.get("SelectedTempSource") or {}
            ident = src.get("Identifier") or ""
            if ident.startswith("/gpu") and "/temperature/" in ident and ident not in seen:
                seen.add(ident)
                sensors.append({
                    "name": gpu_name or (curve.get("Name") or ident),
                    "identifier": ident,
                    "type": "temperature",
                    "source": "FanControl fan-curve temperature source",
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


def _lhm_open():
    """Open a LibreHardwareMonitor Computer (GPU + motherboard enabled)."""
    os.environ["PYTHONNET_RUNTIME"] = "coreclr"
    os.environ["PYTHONNET_CORECLR_RUNTIME_CONFIG"] = LHM_RUNTIME_CONFIG
    import clr
    skip = {"ADLXBindings.dll", "ADLXWrapper.dll", "HidSharp.dll",
            "libMonoPosixHelper.dll", "Mono.Posix.NETStandard.dll"}
    for dll in sorted(os.listdir(LHM_FOLDER)):
        if dll.endswith(".dll") and dll not in skip:
            try:
                clr.AddReference(os.path.join(LHM_FOLDER, dll))
            except Exception:
                pass
    import System
    asm = System.Reflection.Assembly.LoadFrom(
        os.path.join(LHM_FOLDER, "LibreHardwareMonitorLib.dll"))
    try:
        types = asm.GetTypes()
    except System.Reflection.ReflectionTypeLoadException as exc:
        types = [t for t in exc.Types if t is not None]
    computer_type = next(
        (t for t in types
         if t.FullName == "LibreHardwareMonitor.Hardware.Computer"), None)
    if computer_type is None:
        raise RuntimeError("LibreHardwareMonitor.Hardware.Computer not found")
    computer = System.Activator.CreateInstance(computer_type)
    computer.IsGpuEnabled = True
    computer.IsMotherboardEnabled = True
    computer.Open()
    return computer


def _lhm_gpu_temps(computer):
    """Yield (hardware_name, sensor_name, value) for GPU temperature sensors."""
    seen = set()
    out = []
    stack = list(computer.Hardware)
    while stack:
        hw = stack.pop()
        if id(hw) in seen:
            continue
        seen.add(id(hw))
        stack.extend(hw.SubHardware)
        if "Gpu" not in str(hw.HardwareType):
            continue
        try:
            hw.Update()
        except Exception:
            pass
        for sensor in hw.Sensors:
            if str(sensor.SensorType) == "Temperature":
                out.append((hw.Name, sensor.Name, sensor.Value))
    return out


def discover_lhm():
    """Enumerate GPU temperature sensors via LibreHardwareMonitor."""
    try:
        computer = _lhm_open()
        try:
            return [{
                "name": f"{hw_name} - {sensor_name}",
                "identifier": f"{hw_name}::{sensor_name}",
                "type": "temperature",
                "source": "LibreHardwareMonitor",
            } for hw_name, sensor_name, _ in _lhm_gpu_temps(computer)]
        finally:
            computer.Close()
    except Exception as exc:
        print(f"[discovery] LibreHardwareMonitor unavailable: {exc}")
        return []


def discover():
    sensors = discover_lhm()
    fc_sensors, fans = discover_fancontrol()
    if not sensors:  # LHM is authoritative; FanControl only as fallback
        sensors = fc_sensors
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

def _lhm_read(config):
    """Read the primary sensor via a persistent LibreHardwareMonitor session."""
    global _lhm_computer
    if _lhm_computer is None:
        try:
            _lhm_computer = _lhm_open()
        except Exception as exc:
            _lhm_computer = False  # do not retry every poll
            return None, f"LibreHardwareMonitor unavailable: {exc}"
    if _lhm_computer is False:
        return None, "LibreHardwareMonitor unavailable"
    primary = config.get("primary_sensor")
    for hw_name, sensor_name, value in _lhm_gpu_temps(_lhm_computer):
        if value is None:
            continue
        if f"{hw_name}::{sensor_name}" == primary or \
                f"{hw_name} - {sensor_name}" == primary:
            return float(value), "LibreHardwareMonitor"
    return None, f"primary sensor {primary!r} not found in LibreHardwareMonitor"


def read_primary_temp(config):
    """Return (temp_c, source) or (None, reason)."""
    temp, source = _lhm_read(config)
    if temp is not None:
        return temp, source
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
    return None, f"no live temperature reading ({source}; nvidia-smi not found)"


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

def make_icon_path(colour):
    from PIL import Image, ImageDraw
    colours = {"green": (0x2e, 0xcc, 0x3a), "yellow": (0xd9, 0xbf, 0x1a),
               "red": (0xcc, 0x2e, 0x2e), "grey": (0x88, 0x88, 0x88)}
    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # Chip: rounded body in the band colour, white outline, inner square.
    d.rounded_rectangle((3, 5, 29, 27), radius=3, fill=colours[colour],
                        outline=(255, 255, 255), width=1)
    d.rectangle((11, 11, 21, 21), fill=(255, 255, 255))
    path = os.path.join(BASE_DIR, f"_tray_{colour}.ico")
    # RGB (not RGBA): Pillow writes BMP-based ICOs, which LoadImageW accepts;
    # RGBA produces PNG-based ICOs with a malformed header.
    img.convert("RGB").save(path, format="ICO", sizes=[(32, 32)])
    return path


class Tray:
    def __init__(self):
        self.hicon = None
        self.state = None
        self.state_colour = None
        self.stop = threading.Event()
        self.message_map = {
            win32con.WM_DESTROY: self._on_destroy,
            win32con.WM_COMMAND: self._on_command,
            win32con.WM_USER + 20: self._on_taskbar_notify,
        }
        wc = win32gui.WNDCLASS()
        self.hinst = wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = "gpu-temp-guard"
        wc.style = win32con.CS_VREDRAW | win32con.CS_HREDRAW
        wc.hCursor = win32api.LoadCursor(0, win32con.IDC_ARROW)
        wc.hbrBackground = win32con.COLOR_WINDOW
        wc.lpfnWndProc = self.message_map
        try:
            win32gui.RegisterClass(wc)
        except win32gui.error as err:
            if err.winerror != winerror.ERROR_CLASS_ALREADY_EXISTS:
                raise
        self.hwnd = win32gui.CreateWindow(
            wc.lpszClassName, "gpu-temp-guard",
            win32con.WS_OVERLAPPED | win32con.WS_SYSMENU,
            0, 0, win32con.CW_USEDEFAULT, win32con.CW_USEDEFAULT,
            0, 0, self.hinst, None)
        win32gui.UpdateWindow(self.hwnd)

    def _notify(self, command, icon=None, tooltip=""):
        if command == win32gui.NIM_DELETE:
            nid = (self.hwnd, 0)
        else:
            flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
            nid = (self.hwnd, 0, flags, win32con.WM_USER + 20, icon, tooltip)
        try:
            win32gui.Shell_NotifyIcon(command, nid)
        except win32gui.error as exc:
            print(f"[tray] Shell_NotifyIcon({command}) failed: {exc}")

    def set_icon(self, colour, tooltip):
        if (colour, tooltip) == self.state:
            return
        self.state = (colour, tooltip)
        if colour == self.state_colour and self.hicon:
            # Same chip, only the hover hint (temperature) changed.
            self._notify(win32gui.NIM_MODIFY, self.hicon, tooltip)
            return
        self.state_colour = colour
        path = make_icon_path(colour)
        try:
            hicon = win32gui.LoadImage(self.hinst, path, win32con.IMAGE_ICON,
                                       0, 0, win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE)
        except win32gui.error:
            hicon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
        old = self.hicon
        self.hicon = hicon
        self._notify(win32gui.NIM_MODIFY if old else win32gui.NIM_ADD, hicon, tooltip)
        if old:
            win32gui.DestroyIcon(old)

    def _on_taskbar_notify(self, hwnd, msg, wparam, lparam):
        if lparam == win32con.WM_RBUTTONUP:
            menu = win32gui.CreatePopupMenu()
            win32gui.AppendMenu(menu, win32con.MF_STRING, 1, "Exit")
            pos = win32gui.GetCursorPos()
            win32gui.SetForegroundWindow(self.hwnd)
            win32gui.TrackPopupMenu(menu, win32con.TPM_LEFTALIGN,
                                    pos[0], pos[1], 0, self.hwnd, None)
            win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
        return 1

    def _on_command(self, hwnd, msg, wparam, lparam):
        if win32api.LOWORD(wparam) == 1:
            self.stop.set()
            win32gui.DestroyWindow(self.hwnd)
        return 1

    def _on_destroy(self, hwnd, msg, wparam, lparam):
        self._notify(win32gui.NIM_DELETE)
        win32gui.PostQuitMessage(0)
        return 1

    def run(self):
        win32gui.PumpMessages()


def run_guard(config):
    tray = Tray()
    last_override = object()

    def poll():
        nonlocal last_override
        while not tray.stop.is_set():
            temp, source = read_primary_temp(config)
            if temp is None:
                print(f"[guard] no live reading: {source}")
                tray.set_icon("grey", f"GPU Temp Guard - {source}")
            else:
                percent, colour = decide(config, temp)
                tray.set_icon(colour, f"{config['primary_sensor']}: {temp:.0f}°C")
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
