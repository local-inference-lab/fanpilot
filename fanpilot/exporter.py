"""Prometheus exporter for GPU (NVML) and BMC (REST) metrics.

Serves ``/metrics`` on ``exporter.port`` (default 9101). Uses the BMC REST API
for chassis sensors -- much faster than ``ipmitool sdr`` (which can take 10-20 s
per call on some BMCs).
"""
from __future__ import annotations

import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .bmc import BMCClient
from .config import Config

log = logging.getLogger("fanpilot.exporter")


def _collect_nvml() -> list[str]:
    lines: list[str] = []
    try:
        import pynvml
        pynvml.nvmlInit()
    except Exception as e:
        log.warning("nvmlInit failed: %s", e)
        return lines
    try:
        n = pynvml.nvmlDeviceGetCount()
        lines += [
            "# HELP gpu_count Number of GPUs detected by NVML.",
            "# TYPE gpu_count gauge",
            f"gpu_count {n}",
            "# HELP gpu_temperature_celsius GPU core temperature.",
            "# TYPE gpu_temperature_celsius gauge",
            "# HELP gpu_fan_pwm_percent Per-fan PWM percent (0-100).",
            "# TYPE gpu_fan_pwm_percent gauge",
            "# HELP gpu_power_watts Current GPU power draw in W.",
            "# TYPE gpu_power_watts gauge",
            "# HELP gpu_power_limit_watts Configured power limit in W.",
            "# TYPE gpu_power_limit_watts gauge",
            "# HELP gpu_memory_used_bytes GPU memory used in bytes.",
            "# TYPE gpu_memory_used_bytes gauge",
            "# HELP gpu_memory_total_bytes GPU memory total in bytes.",
            "# TYPE gpu_memory_total_bytes gauge",
            "# HELP gpu_utilization_percent GPU compute utilization percent.",
            "# TYPE gpu_utilization_percent gauge",
            "# HELP gpu_memory_utilization_percent GPU memory bandwidth utilization percent.",
            "# TYPE gpu_memory_utilization_percent gauge",
            "# HELP gpu_clock_graphics_mhz Current graphics clock MHz.",
            "# TYPE gpu_clock_graphics_mhz gauge",
            "# HELP gpu_clock_memory_mhz Current memory clock MHz.",
            "# TYPE gpu_clock_memory_mhz gauge",
            "# HELP gpu_pcie_link_gen Current PCIe link generation.",
            "# TYPE gpu_pcie_link_gen gauge",
            "# HELP gpu_pcie_link_width Current PCIe link width.",
            "# TYPE gpu_pcie_link_width gauge",
        ]
        for i in range(n):
            try:
                h = pynvml.nvmlDeviceGetHandleByIndex(i)
                name = pynvml.nvmlDeviceGetName(h).replace('"', "'")
                base = f'gpu="{i}",name="{name}"'
                lines.append(f'gpu_temperature_celsius{{{base}}} '
                             f'{pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)}')
                try:
                    for f in range(pynvml.nvmlDeviceGetNumFans(h)):
                        lines.append(f'gpu_fan_pwm_percent{{{base},fan="{f}"}} '
                                     f'{pynvml.nvmlDeviceGetFanSpeed_v2(h, f)}')
                except Exception:
                    pass
                try:
                    lines.append(f'gpu_power_watts{{{base}}} '
                                 f'{pynvml.nvmlDeviceGetPowerUsage(h)/1000.0:.1f}')
                except Exception:
                    pass
                try:
                    lines.append(f'gpu_power_limit_watts{{{base}}} '
                                 f'{pynvml.nvmlDeviceGetPowerManagementLimit(h)/1000.0:.1f}')
                except Exception:
                    pass
                try:
                    m = pynvml.nvmlDeviceGetMemoryInfo(h)
                    lines.append(f'gpu_memory_used_bytes{{{base}}} {m.used}')
                    lines.append(f'gpu_memory_total_bytes{{{base}}} {m.total}')
                except Exception:
                    pass
                try:
                    u = pynvml.nvmlDeviceGetUtilizationRates(h)
                    lines.append(f'gpu_utilization_percent{{{base}}} {u.gpu}')
                    lines.append(f'gpu_memory_utilization_percent{{{base}}} {u.memory}')
                except Exception:
                    pass
                try:
                    lines.append(f'gpu_clock_graphics_mhz{{{base}}} '
                                 f'{pynvml.nvmlDeviceGetClockInfo(h, pynvml.NVML_CLOCK_GRAPHICS)}')
                    lines.append(f'gpu_clock_memory_mhz{{{base}}} '
                                 f'{pynvml.nvmlDeviceGetClockInfo(h, pynvml.NVML_CLOCK_MEM)}')
                except Exception:
                    pass
                try:
                    lines.append(f'gpu_pcie_link_gen{{{base}}} '
                                 f'{pynvml.nvmlDeviceGetCurrPcieLinkGeneration(h)}')
                    lines.append(f'gpu_pcie_link_width{{{base}}} '
                                 f'{pynvml.nvmlDeviceGetCurrPcieLinkWidth(h)}')
                except Exception:
                    pass
            except Exception as e:
                log.debug("GPU %d: %s", i, e)
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
    return lines


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _collect_bmc(bmc: BMCClient) -> list[str]:
    lines: list[str] = []
    try:
        sensors = bmc.get("/api/dashboardsensors")
        readings = bmc.get("/api/detail_sensors_readings")
    except Exception as e:
        log.warning("BMC sensor fetch failed: %s", e)
        return lines

    by_name = {r.get("name", ""): r for r in readings if isinstance(r, dict)}
    lines += [
        "# HELP system_fan_rpm Fan tachometer reading from BMC (RPM).",
        "# TYPE system_fan_rpm gauge",
        "# HELP system_fan_present 1 if BMC reports a reading, else 0.",
        "# TYPE system_fan_present gauge",
        "# HELP system_temperature_celsius System temperature sensor (C).",
        "# TYPE system_temperature_celsius gauge",
        "# HELP system_voltage_volts System voltage sensor (V).",
        "# TYPE system_voltage_volts gauge",
    ]
    for s in sensors:
        if not isinstance(s, dict):
            continue
        name = s.get("name", "")
        r = by_name.get(name, {})
        unit = r.get("unit", "")
        val = _num(r.get("reading"))
        if name.startswith("FAN") or (name.startswith("STS_PSU") and "Fan" in name):
            if val is not None and unit and "RPM" in unit:
                lines.append(f'system_fan_rpm{{name="{name}"}} {val:.0f}')
                lines.append(f'system_fan_present{{name="{name}"}} 1')
            else:
                lines.append(f'system_fan_present{{name="{name}"}} 0')
        elif name.startswith("TEMP") or name == "FSC_INDEX":
            if val is not None and val > -100:
                lines.append(f'system_temperature_celsius{{name="{name}"}} {val:.1f}')
        elif name.startswith("VOLT"):
            if val is not None:
                lines.append(f'system_voltage_volts{{name="{name}"}} {val:.3f}')
    return lines


def serve(cfg: Config) -> None:
    bmc = BMCClient(cfg.bmc)
    cache = {"ts": 0.0, "body": b""}

    def render() -> bytes:
        now = time.time()
        if cache["body"] and now - cache["ts"] < cfg.exporter.scrape_cache_s:
            return cache["body"]
        parts = _collect_nvml() + _collect_bmc(bmc)
        body = ("\n".join(parts) + "\n").encode()
        cache["ts"], cache["body"] = now, body
        return body

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                if self.path != "/metrics":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = render()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *a):
            pass

    log.info("Exporter on 0.0.0.0:%d", cfg.exporter.port)
    ThreadingHTTPServer(("0.0.0.0", cfg.exporter.port), Handler).serve_forever()
