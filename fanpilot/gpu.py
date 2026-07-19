"""NVIDIA GPU telemetry and card-fan control via NVML (pynvml).

Note: RTX PRO 6000 Blackwell (and other workstation cards) expose 2 fans per
card via ``nvmlDeviceGetNumFans`` and accept ``nvmlDeviceSetFanSpeed_v2``.
``nvmlDeviceSetDefaultFanSpeed_v2`` hands control back to the driver's own
curve. RPM readout is generally not available on workstation cards; only PWM %.
"""
from __future__ import annotations

import logging

log = logging.getLogger("fanpilot.gpu")

_INITED = False


def init() -> bool:
    """Lazy, idempotent NVML init. Returns True on success."""
    global _INITED
    if _INITED:
        return True
    try:
        import pynvml
        pynvml.nvmlInit()
        _INITED = True
        return True
    except Exception as e:
        log.warning("NVML init failed (GPU card fans disabled): %s", e)
        return False


def shutdown() -> None:
    global _INITED
    if not _INITED:
        return
    try:
        import pynvml
        pynvml.nvmlShutdown()
    except Exception:
        pass
    _INITED = False


def count() -> int:
    if not init():
        return 0
    import pynvml
    try:
        return pynvml.nvmlDeviceGetCount()
    except Exception as e:
        log.warning("nvmlDeviceGetCount failed: %s", e)
        return 0


def temperatures_and_powers() -> tuple[list[int], list[float]]:
    """(temps C, power draw W) in device-index order."""
    if not init():
        return [], []
    import pynvml
    temps, powers = [], []
    for i in range(count()):
        try:
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            temps.append(pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU))
            powers.append(pynvml.nvmlDeviceGetPowerUsage(h) / 1000.0)
        except Exception as e:
            log.debug("GPU %d telemetry failed: %s", i, e)
    return temps, powers


def temperature(idx: int) -> int | None:
    if not init():
        return None
    import pynvml
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(idx)
        return pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
    except Exception as e:
        log.debug("temperature(%d) failed: %s", idx, e)
        return None


def set_fan_pwm(idx: int, pwm: int) -> int:
    """Set every fan on one card to ``pwm`` %. Returns number of fans set."""
    if not init():
        return 0
    import pynvml
    pwm = max(0, min(100, int(pwm)))
    ok = 0
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(idx)
        for f in range(pynvml.nvmlDeviceGetNumFans(h)):
            pynvml.nvmlDeviceSetFanSpeed_v2(h, f, pwm)
            ok += 1
    except Exception as e:
        log.warning("set_fan_pwm(idx=%d, pwm=%d) failed: %s", idx, pwm, e)
    return ok


def set_fan_auto(idx: int) -> None:
    """Return one card's fans to the driver's default control."""
    if not init():
        return
    import pynvml
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(idx)
        for f in range(pynvml.nvmlDeviceGetNumFans(h)):
            pynvml.nvmlDeviceSetDefaultFanSpeed_v2(h, f)
    except Exception as e:
        log.warning("set_fan_auto(idx=%d) failed: %s", idx, e)


def all_fans_auto() -> None:
    """Return every GPU's fans to driver auto."""
    for i in range(count()):
        set_fan_auto(i)
    log.info("All GPU card fans returned to driver auto.")
