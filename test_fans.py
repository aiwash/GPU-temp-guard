#!/usr/bin/env python3
"""Fan test: set every non-ignored fan in config.json to the highest
fan_percent in its curve, and hold it until the console is closed.

Controls fans directly via LibreHardwareMonitorLib (pythonnet/coreclr),
the same library FanControl uses - no FanControl GUI is started.
Run via run-test-fans.bat (elevates, so motherboard fan controls are
visible). Closing the console / Ctrl+C releases the fans (SetDefault,
motherboard auto control). A detached watchdog also releases them if
the console is closed abruptly, which kills Python without cleanup.
"""

import json
import os
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LHM_FOLDER = r"C:\Program Files (x86)\FanControl"
LHM_RUNTIME_CONFIG = r"C:\Program Files (x86)\FanControl\Configurations\FanControl.Service.runtimeconfig.json"


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        print(f"config.json unreadable: {exc}")
        return None


def target_percent(config):
    """Highest fan_percent specified in the curve."""
    percents = [p.get("fan_percent") for p in config.get("curve", [])
                if isinstance(p.get("fan_percent"), (int, float))]
    if not percents:
        return None
    return max(percents)


def controlled_fans(config):
    """Fans in config, excluding fan_ignore (matched by name or identifier)."""
    ignored = set(config.get("fan_ignore", []))
    return [f for f in config.get("fans", [])
            if f.get("name") not in ignored and f.get("identifier") not in ignored]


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


def _controls_by_identifier(computer):
    """Map sensor Identifier -> control, for sensors that have a control."""
    out = {}
    stack = list(computer.Hardware)
    seen = set()
    while stack:
        hw = stack.pop()
        if id(hw) in seen:
            continue
        seen.add(id(hw))
        stack.extend(hw.SubHardware)
        try:
            hw.Update()
        except Exception:
            pass
        for sensor in hw.Sensors:
            if sensor.Control is not None:
                out[str(sensor.Identifier)] = sensor.Control
    return out


def apply_percent(computer, fans, percent):
    """Set each fan's control to percent (manual), or release it if None."""
    controls = _controls_by_identifier(computer)
    applied = []
    for fan in fans:
        control = controls.get(fan.get("identifier"))
        if control is None:
            print(f"[test_fans] no control found for {fan.get('name')} "
                  f"({fan.get('identifier')}) - run elevated")
            continue
        try:
            if percent is None:
                control.SetDefault()
            else:
                control.SetSoftware(float(percent))
            applied.append(fan.get("name"))
        except Exception as exc:
            print(f"[test_fans] failed to set {fan.get('name')}: {exc}")
    return applied


def release_all():
    """Release all controlled fans (motherboard auto control)."""
    config = load_config()
    if not config:
        return 1
    try:
        computer = _lhm_open()
        try:
            apply_percent(computer, controlled_fans(config), None)
        finally:
            computer.Close()
    except Exception as exc:
        print(f"[test_fans] release failed: {exc}")
        return 1
    print("[test_fans] overrides released (motherboard auto control)")
    return 0


def pid_alive(pid):
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{ exit 0 }} else {{ exit 1 }}"],
            capture_output=True, text=True, timeout=15)
        return out.returncode == 0
    except Exception:
        return False


def spawn_watchdog():
    """Detached watchdog: releases fans if this process is killed."""
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--watchdog", str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as exc:
        print(f"[test_fans] failed to start watchdog: {exc}")


def watchdog_main(pid):
    while pid_alive(pid):
        time.sleep(2)
    return release_all()


def main():
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW("test_fans")
    except Exception:
        pass
    config = load_config()
    if config is None:
        return 1
    target = target_percent(config)
    if target is None or not 0 <= target <= 100:
        print("Invalid config: curve has no valid fan_percent (0-100).")
        return 1
    fans = controlled_fans(config)
    if not fans:
        print("[test_fans] no fans to control (all ignored or none in config)")
        return 1
    interval = config.get("poll_interval_seconds")
    if not isinstance(interval, (int, float)) or interval <= 0:
        interval = 2
    print("=" * 60)
    print(f"Fan test WORKING: setting {len(fans)} fan(s) to {target}%")
    for f in fans:
        print(f"  - {f.get('name')} ({f.get('identifier')}) -> {target}%")
    print("Close this console (or press Ctrl+C) to stop and release the fans.")
    print("=" * 60)
    try:
        computer = _lhm_open()
    except Exception as exc:
        print(f"[test_fans] LibreHardwareMonitor unavailable: {exc}")
        return 1
    try:
        applied = apply_percent(computer, fans, target)
        if not applied:
            print("[test_fans] no fan controls applied - check elevation / config")
            return 1
        spawn_watchdog()
        while True:
            time.sleep(interval)
            apply_percent(computer, fans, target)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            apply_percent(computer, fans, None)
        except Exception:
            pass
        try:
            computer.Close()
        except Exception:
            pass
    print("[test_fans] stopped")
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--watchdog":
        sys.exit(watchdog_main(int(sys.argv[2])))
    if len(sys.argv) >= 2 and sys.argv[1] == "--release":
        sys.exit(release_all())
    sys.exit(main())
