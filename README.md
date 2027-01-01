# GPU-temp-guard

For certain GPU temps, override motherboard fans with user-selected values.

## Dependencies

Two external libraries are needed: **Pillow** (draws the tray icon) and
**pythonnet** (loads LibreHardwareMonitorLib from FanControl for live
GPU temperature readings). Everything else is Python standard library
(`ctypes`, `json`, `os`, `shutil`, `subprocess`, `sys`, `threading`,
`time`). Install:

```powershell
pip install -r requirements.txt
```

## Usage

1. First run: `python gpu_temp_guard.py` — discovers GPU temperature
   sensors (via LibreHardwareMonitor, falling back to FanControl's
   `userConfig.json`, `nvidia-smi`, and WMI) and fans, and writes
   `config.json` with a 3-point curve template, a dummy
   `primary_sensor` (to be replaced with a GPU name from `gpu_sensors`),
   and a dummy `fan_ignore` entry.
2. Edit `config.json`: set `primary_sensor` to a GPU name from
   `gpu_sensors`, adjust the curve, and replace the `fan_ignore` dummy
   with real fan names. The guard refuses to start while dummies remain.
3. Second run: the guard appears in the tray. The icon shows the
   primary sensor temperature: green below the second curve point,
   yellow between the second and third, red at/above the third.
   Right-click offers only **Exit**.

## Control

- Below point 1: motherboard auto control (override released).
- Point 1 to point 2: override to point 1 `fan_percent`.
- Point 2 to point 3: override to point 2 `fan_percent`.
- At/above point 3: 100%.

Ignored fans are never touched. Overrides are written to FanControl's
`userConfig.json` (`ManualControl`) when FanControl is not running;
otherwise the desired override is logged (dry-run). Live temperature
reading uses LibreHardwareMonitor (via pythonnet/coreclr) for the
selected primary sensor, falling back to `nvidia-smi`. If no backend
can read the sensor, the icon shows grey `?` and the guard logs that
no live reading is available.
