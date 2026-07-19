# Architecture & hardware notes

Field notes from building fanpilot on an ASRock Rack GENOAD24QM32-2L2T/BCM with
16× RTX PRO 6000 Blackwell. Useful if you're porting to another board.

## Why the BMC REST API, not `ipmitool raw`

Most ASRock Rack fan-control guides online use OEM IPMI raw commands:

```
ipmitool raw 0x3a 0x01 <8 duty bytes>     # set fan duty
ipmitool raw 0x3a 0xd6/0xd7/0xda ...      # mode / read
```

On this board (BMC firmware 10.11) **every one of these returns
`rsp=0xc1 "Invalid command"`** — the OEM handlers simply aren't implemented in
this firmware generation. Worse, blindly probing the `0x3a` OEM space is
dangerous: one undocumented command (`0x3a 0x80 …`) reset the BMC and left the
host-side KCS bridge wedged (`/dev/ipmi0` I/O errors, kernel logging
`BMC returned incorrect response, got netfn 0 cmd 0`), and continuing to poke it
took the whole host down. **Do not brute-force the OEM raw space.**

The BMC's own web UI drives fans through a REST API, which *is* stable and
documented-by-behavior. fanpilot uses that:

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/api/session` | login → `CSRFToken` + session cookie |
| `DELETE` | `/api/session` | logout |
| `GET/POST` | `/api/settings/fan/mode` | per-fan mode: `0`=auto, `1`=custom, `2`=manual |
| `GET/POST` | `/api/settings/fan/manual` | per-fan manual duty `duty1..N` (0–100) |
| `GET` | `/api/dashboardsensors` | sensor inventory |
| `GET` | `/api/detail_sensors_readings` | readings (fan RPM, temps, volts) |
| `GET` | `/api/settings/fan/names` | fan id ↔ name map |

To drive a fan you set its mode to `2` (manual) once, then POST `duty<i>` values.
Leaving a fan out of `controlled` keeps it in whatever mode the BMC had it — e.g.
the CPU fan on `auto`.

### KCS enable

If `ipmitool -I open` fails with I/O errors and `/dev/ipmi0` is missing, the KCS
interface may be disabled in the BMC. Check `/api/settings/ipmi_disable_interfaces`
(`ipmi_over_kcs`), `POST` it back to `1`, and reload `ipmi_si`. fanpilot itself
does **not** need KCS — it only uses the REST API — but the Prometheus exporter's
sensor reads are much faster over REST than over `ipmitool sdr` (which took
10–20 s per call here).

## Hybrid case-fan signal: temperature ∨ power

Chassis fans on GPU max temperature alone react late: the GPU card fans push heat
into the chassis, temperature rises only after it accumulates, and the case fans
lag. So fanpilot also reads **total GPU power draw** (`nvmlDeviceGetPowerUsage`)
and takes `max(temp_curve(GPU_max), power_curve(sum_power))`. Power tracks heat
output instantly — 16× 600 W ≈ 9.6 kW at full tilt — so the case fans ramp up
before the chassis heats up, and ramp down on temperature (with hysteresis) once
load drops.

The BMC inlet/outlet temperature sensors on this board turned out to be nearly
static and not usable as a "chassis heat buildup" signal, so they're exported for
visibility but not used in the control loop.

## GPU card fans (NVML)

Workstation Blackwell cards expose 2 fans each:

- `nvmlDeviceGetNumFans` → 2
- `nvmlDeviceSetFanSpeed_v2(h, fan, pwm)` → manual per-fan PWM
- `nvmlDeviceSetDefaultFanSpeed_v2(h, fan)` → back to driver auto
- RPM readout is **not** available on workstation cards; only PWM %.

fanpilot drives each card on its own temperature so idle cards stay quiet.

## Blackwell quirks worth knowing

- **`nvidia-smi -gtt` (GPU target temperature) is a no-op** on RTX PRO 6000
  Blackwell — it returns `Target Temperature Threshold not supported`. Don't rely
  on it for throttle avoidance; it doesn't set anything.
- **Reported temperature thresholds are bogus**: `Slowdown -2 C`, `Shutdown -5 C`.
  A known firmware/driver issue. The card still self-protects on junction temp and
  power, but you can't read a meaningful slowdown limit.
- **Autonomous PCIe link-speed changes** can cause AER errors / hotplug-down /
  crashes on Blackwell. The mitigation (disable Hardware Autonomous Speed/Width in
  `LnkCtl`/`LnkCtl2` *before* the driver loads) is out of scope for fanpilot but
  documented here because it lives on the same machines.

## Failsafe & restore

- No GPU telemetry (NVML failure) → case fans go to `failsafe_pwm` (default 90 %).
- On SIGTERM/SIGINT the daemon writes `failsafe_pwm`, restores the fan
  mode/duty snapshot it took at startup (persisted to
  `daemon.state_file` so `fanpilot restore` works even after a crash), and hands
  GPU card fans back to driver auto.
