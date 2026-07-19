"""Configuration for fanpilot.

Built-in defaults are merged with an optional TOML file. Search order:
  1. path passed explicitly (e.g. ``--config``)
  2. ``$FANPILOT_CONFIG``
  3. ``./fanpilot.toml``
  4. ``/etc/fanpilot/fanpilot.toml``

The BMC password may be supplied via the ``FANPILOT_BMC_PASSWORD`` environment
variable, which takes precedence over the file. This is the recommended way to
keep the secret out of a world-readable config on systemd deployments.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

Curve = list[tuple[float, float]]

_SEARCH = ["fanpilot.toml", "/etc/fanpilot/fanpilot.toml"]


@dataclass
class BMCConfig:
    url: str = "https://169.254.0.17"
    user: str = "admin"
    password: str = "changeme"
    verify_tls: bool = False
    timeout_s: float = 8.0


@dataclass
class CaseFanConfig:
    # BMC fan IDs (1..N per /api/settings/fan/names) that fanpilot drives.
    # Fans not listed here are left in their existing BMC mode (e.g. CPU auto).
    controlled: list[int] = field(default_factory=lambda: [1, 2, 4, 5, 6, 7, 8])
    # GPU max temperature (C) -> PWM %.
    temp_curve: Curve = field(default_factory=lambda: [
        (40, 30), (55, 40), (65, 55), (75, 75), (82, 95), (87, 100)])
    # Sum of all GPU power (W) -> PWM %. Proactive signal: how much heat is being
    # dumped into the chassis, independent of the (lagging) temperature reading.
    power_curve: Curve = field(default_factory=lambda: [
        (1000, 30), (2000, 45), (4000, 60), (6000, 80), (8000, 100)])
    # PWM used when telemetry is unavailable or on shutdown.
    failsafe_pwm: int = 90


@dataclass
class GPUFanConfig:
    enabled: bool = True
    # Per-card GPU temperature (C) -> PWM %.
    curve: Curve = field(default_factory=lambda: [
        (40, 30), (60, 50), (70, 70), (75, 85), (80, 100)])


@dataclass
class DaemonConfig:
    poll_interval_s: float = 5.0
    min_change_pct: int = 3  # only write when target moves at least this much
    state_file: str = "/var/lib/fanpilot/state.json"


@dataclass
class ExporterConfig:
    port: int = 9101
    scrape_cache_s: float = 5.0


@dataclass
class Config:
    bmc: BMCConfig = field(default_factory=BMCConfig)
    case_fans: CaseFanConfig = field(default_factory=CaseFanConfig)
    gpu_fans: GPUFanConfig = field(default_factory=GPUFanConfig)
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    exporter: ExporterConfig = field(default_factory=ExporterConfig)


def _as_curve(raw) -> Curve:
    return [(float(a), float(b)) for a, b in raw]


def _merge(obj, data: dict, curve_keys=()) -> None:
    for key, val in data.items():
        if not hasattr(obj, key):
            continue
        if key in curve_keys:
            val = _as_curve(val)
        setattr(obj, key, val)


def find_config(explicit: str | None = None) -> Path | None:
    candidates = [explicit, os.environ.get("FANPILOT_CONFIG"), *_SEARCH]
    for c in candidates:
        if c and Path(c).is_file():
            return Path(c)
    return None


def load(path: str | None = None) -> Config:
    cfg = Config()
    fpath = find_config(path)
    if fpath:
        data = tomllib.loads(fpath.read_text())
        _merge(cfg.bmc, data.get("bmc", {}))
        _merge(cfg.case_fans, data.get("case_fans", {}),
               curve_keys=("temp_curve", "power_curve"))
        _merge(cfg.gpu_fans, data.get("gpu_fans", {}), curve_keys=("curve",))
        _merge(cfg.daemon, data.get("daemon", {}))
        _merge(cfg.exporter, data.get("exporter", {}))

    env_pw = os.environ.get("FANPILOT_BMC_PASSWORD")
    if env_pw:
        cfg.bmc.password = env_pw
    return cfg
