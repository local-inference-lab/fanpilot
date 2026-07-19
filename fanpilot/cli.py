"""fanpilot command-line interface.

    fanpilot run                 # control daemon (case + GPU fans)
    fanpilot exporter            # Prometheus metrics exporter
    fanpilot status              # GPU temps + BMC fan modes/duty + RPM
    fanpilot set <pwm|auto>      # set controlled case fans manually
    fanpilot restore             # restore saved BMC state + GPU auto
    fanpilot gpu <idx|all> <pwm|auto>   # set GPU card fans directly
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import gpu
from .bmc import BMCClient, MODE_MANUAL
from .config import load


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=logging.DEBUG if verbose else logging.INFO,
    )


# -- subcommands ----------------------------------------------------------

def cmd_run(cfg, _args) -> int:
    from .daemon import run
    return run(cfg) or 0


def cmd_exporter(cfg, _args) -> int:
    from .exporter import serve
    serve(cfg)
    return 0


def cmd_status(cfg, _args) -> int:
    temps, powers = gpu.temperatures_and_powers()
    if temps:
        print(f"GPU temps (C): {temps}")
        print(f"  max={max(temps)}  avg={sum(temps)/len(temps):.1f}  "
              f"total_power={sum(powers):.0f} W")
    else:
        print("GPU telemetry: unavailable")
    print()

    bmc = BMCClient(cfg.bmc)
    try:
        mode = bmc.get_fan_mode()
        manual = bmc.get_fan_manual()
    except Exception as e:
        print(f"BMC query failed: {e}")
        return 1
    label = {0: "auto", 1: "custom", 2: "manual"}
    controlled = set(cfg.case_fans.controlled)
    print("BMC fans (mode / manual duty):")
    for i in range(1, mode.get("num_of_fan", 16) + 1):
        m = mode.get(f"fan{i}", "?")
        d = manual.get(f"duty{i}", "?")
        mark = "  <- controlled" if i in controlled else ""
        print(f"  FAN{i:<2d} mode={m} ({label.get(m, m):<7}) duty={d}%{mark}")
    try:
        for s in bmc.get("/api/dashboardsensors"):
            pass  # RPM printed below via readings
        readings = {r.get("name", ""): r for r in
                    bmc.get("/api/detail_sensors_readings") if isinstance(r, dict)}
        rpm = {n: r for n, r in readings.items() if n.startswith("FAN")}
        if rpm:
            print("\nFan RPM:")
            for name, r in rpm.items():
                unit = r.get("unit", "")
                val = r.get("reading", "")
                if unit and "RPM" in unit:
                    print(f"  {name:10s} {val} RPM")
    except Exception:
        pass
    finally:
        bmc.logout()
    return 0


def cmd_set(cfg, args) -> int:
    fans = cfg.case_fans.controlled
    bmc = BMCClient(cfg.bmc)
    try:
        bmc.ensure_manual_mode(fans)
        if args.value == "auto":
            saved = bmc.get_fan_mode()
            for i in fans:
                saved[f"fan{i}"] = 0
            bmc.set_fan_mode(saved)
            print(f"FAN{fans} -> auto")
        else:
            pwm = int(args.value)
            bmc.apply_duty(fans, pwm)
            print(f"FAN{fans} -> {pwm}%")
    finally:
        bmc.logout()
    print("note: `fanpilot run` (systemd: fanpilot.service) will override this "
          "within one poll if it is running.")
    return 0


def cmd_restore(cfg, _args) -> int:
    from .daemon import load_state, clear_state
    state = load_state(Path(cfg.daemon.state_file))
    bmc = BMCClient(cfg.bmc)
    try:
        if state:
            mode, manual = state
            bmc.restore(mode, manual)
            clear_state(Path(cfg.daemon.state_file))
        else:
            print("no saved state; putting controlled fans back to auto")
            saved = bmc.get_fan_mode()
            for i in cfg.case_fans.controlled:
                saved[f"fan{i}"] = 0
            bmc.set_fan_mode(saved)
        if cfg.gpu_fans.enabled:
            gpu.all_fans_auto()
    finally:
        gpu.shutdown()
        bmc.logout()
    return 0


def cmd_gpu(cfg, args) -> int:
    n = gpu.count()
    if n == 0:
        print("no GPUs / NVML unavailable")
        return 1
    if args.target == "all":
        idxs = list(range(n))
    else:
        try:
            g = int(args.target)
        except ValueError:
            print(f"error: '{args.target}' is not a GPU index or 'all'")
            return 1
        if not 0 <= g < n:
            print(f"error: GPU index must be 0-{n-1}")
            return 1
        idxs = [g]
    for i in idxs:
        if args.value == "auto":
            gpu.set_fan_auto(i)
            print(f"GPU {i} -> auto")
        else:
            pwm = int(args.value)
            k = gpu.set_fan_pwm(i, pwm)
            print(f"GPU {i}: {k} fan(s) -> {pwm}%")
    gpu.shutdown()
    return 0


def _pct(v: str) -> str:
    if v == "auto":
        return v
    iv = int(v)
    if not 0 <= iv <= 100:
        raise argparse.ArgumentTypeError("PWM must be 0-100 or 'auto'")
    return v


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="fanpilot", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-c", "--config", help="path to fanpilot.toml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("run", help="control daemon")
    sub.add_parser("exporter", help="Prometheus exporter")
    sub.add_parser("status", help="show temps + fan state")

    sp = sub.add_parser("set", help="set case fans manually")
    sp.add_argument("value", type=_pct, help="0-100 or 'auto'")

    sub.add_parser("restore", help="restore saved BMC state + GPU auto")

    sg = sub.add_parser("gpu", help="set GPU card fans")
    sg.add_argument("target", help="GPU index or 'all'")
    sg.add_argument("value", type=_pct, help="0-100 or 'auto'")

    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = load(args.config)

    handlers = {
        "run": cmd_run, "exporter": cmd_exporter, "status": cmd_status,
        "set": cmd_set, "restore": cmd_restore, "gpu": cmd_gpu,
    }
    return handlers[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
