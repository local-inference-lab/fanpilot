"""fanpilot control daemon.

Every poll:
  * Case fans (BMC) get ``max(temp_curve(GPU_max), power_curve(sum GPU power))``.
    The power term is proactive -- it ramps the chassis fans on the heat being
    dumped in, before the temperature reading has caught up.
  * Each GPU's card fans (NVML) get ``gpu_curve(that card's temperature)``.

On exit (SIGINT/SIGTERM) it drives a failsafe PWM, restores the BMC fans to the
mode/duty captured at startup, and hands GPU card fans back to driver auto.
"""
from __future__ import annotations

import json
import logging
import signal
import sys
import time
from pathlib import Path

from . import gpu
from .bmc import BMCClient
from .config import Config
from .curves import interp

log = logging.getLogger("fanpilot.daemon")


def _save_state(path: Path, mode: dict, manual: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mode": mode, "manual": manual}, indent=2))
    except Exception as e:
        log.warning("could not write state %s: %s", path, e)


def load_state(path: Path) -> tuple[dict, dict] | None:
    if not path.exists():
        return None
    try:
        j = json.loads(path.read_text())
        return j["mode"], j["manual"]
    except Exception as e:
        log.warning("could not read state %s: %s", path, e)
        return None


def clear_state(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


def run(cfg: Config) -> int:
    bmc = BMCClient(cfg.bmc)
    fans = cfg.case_fans.controlled
    state_path = Path(cfg.daemon.state_file)
    poll = cfg.daemon.poll_interval_s
    min_change = cfg.daemon.min_change_pct

    saved_mode = bmc.get_fan_mode()
    saved_manual = bmc.get_fan_manual()
    _save_state(state_path, saved_mode, saved_manual)
    bmc.ensure_manual_mode(fans)

    gpu_enabled = cfg.gpu_fans.enabled and gpu.count() > 0
    n_gpu = gpu.count() if gpu_enabled else 0
    if gpu_enabled:
        log.info("NVML: %d GPU(s), per-card fan control enabled.", n_gpu)
    else:
        log.info("GPU card fan control disabled (no NVML / disabled in config).")

    last_case = -1
    last_case_write = 0.0
    last_card: dict[int, int] = {}
    last_card_write: dict[int, float] = {}

    def cleanup(signum=None, _frame=None):
        log.warning("Shutting down -- failsafe + restore.")
        try:
            try:
                bmc.apply_duty(fans, cfg.case_fans.failsafe_pwm)
            except Exception as e:
                log.error("failsafe duty failed: %s", e)
            if gpu_enabled:
                try:
                    gpu.all_fans_auto()
                except Exception as e:
                    log.error("gpu restore failed: %s", e)
            bmc.restore(saved_mode, saved_manual)
        finally:
            gpu.shutdown()
            clear_state(state_path)
            bmc.logout()
            sys.exit(0 if signum is None else 128 + int(signum))

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    log.info("Started. case fans=%s temp_curve=%s power_curve=%s gpu_curve=%s poll=%ss",
             fans, cfg.case_fans.temp_curve, cfg.case_fans.power_curve,
             cfg.gpu_fans.curve, poll)

    while True:
        temps, powers = gpu.temperatures_and_powers()
        if not temps:
            log.warning("no GPU telemetry -> case failsafe %d%%", cfg.case_fans.failsafe_pwm)
            if last_case != cfg.case_fans.failsafe_pwm:
                try:
                    bmc.apply_duty(fans, cfg.case_fans.failsafe_pwm)
                    last_case = cfg.case_fans.failsafe_pwm
                    last_case_write = time.time()
                except Exception as e:
                    log.error("apply_duty failed: %s", e)
            time.sleep(poll)
            continue

        gpu_max = max(temps)
        p_total = sum(powers)
        pwm_temp = interp(gpu_max, cfg.case_fans.temp_curve)
        pwm_power = interp(p_total, cfg.case_fans.power_curve)
        target = max(pwm_temp, pwm_power)
        driver = "temp" if pwm_temp >= pwm_power else "power"

        force = (time.time() - last_case_write) > 60
        if last_case < 0 or abs(target - last_case) >= min_change or force:
            try:
                bmc.apply_duty(fans, target)
                log.info("GPUmax=%d C avg=%.1f C Ptot=%.0f W -> case %d%% "
                         "(temp->%d%%, power->%d%%, by %s)",
                         gpu_max, sum(temps) / len(temps), p_total,
                         target, pwm_temp, pwm_power, driver)
                last_case = target
                last_case_write = time.time()
            except Exception as e:
                log.error("apply_duty failed: %s", e)

        if gpu_enabled:
            now = time.time()
            changes = []
            for i in range(n_gpu):
                t = gpu.temperature(i)
                if t is None:
                    continue
                card_target = interp(t, cfg.gpu_fans.curve)
                last = last_card.get(i, -1)
                cforce = (now - last_card_write.get(i, 0.0)) > 60
                if last < 0 or abs(card_target - last) >= min_change or cforce:
                    gpu.set_fan_pwm(i, card_target)
                    last_card[i] = card_target
                    last_card_write[i] = now
                    changes.append(f"GPU{i}({t}C->{card_target}%)")
            if changes:
                log.info("GPU card fans: %s", " ".join(changes))

        time.sleep(poll)
