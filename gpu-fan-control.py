#!/usr/bin/env python3
"""GPU-temperature-based fan control daemon for ASRock Rack motherboards (AST2600 BMC).

Polls GPU temps via nvidia-smi and sets chassis fan duty cycle via IPMI
raw commands. Fans stay at minimum when GPUs are idle, ramp up based on
a configurable fan curve when GPU compute processes are detected.

Tested on: ASRock Rack B650D4U-2L2T/BCM (BMC firmware 5.02)
Should work on other ASRock Rack boards with AST2600 BMC.

Requires: ipmitool, nvidia-smi, root privileges
Usage:
  sudo python3 gpu-fan-control.py              # run in foreground
  sudo python3 gpu-fan-control.py --dry-run    # log but don't send IPMI commands
  sudo python3 gpu-fan-control.py --restore    # restore auto fan mode and exit
  sudo python3 gpu-fan-control.py --channels 1,5  # control specific fan channels
"""
import argparse
import logging
import signal
import subprocess
import sys
import time

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

POLL_INTERVAL = 15       # seconds between temp checks when GPU active
POLL_INTERVAL_IDLE = 60  # seconds between temp checks when idle

# Fan curve: (gpu_temp_C, duty_percent)
# Linear interpolation between points. Below first point = first duty.
# Above last point = last duty.
FAN_CURVE = [
    (40, 40),   # GPU active, light load (matches MIN_DUTY)
    (50, 50),   # moderate
    (60, 65),   # heavy
    (70, 80),   # high
    (75, 90),   # very high
    (80, 100),  # thermal limit — full blast
]

# Temperature below which fans drop to minimum (GPU idle). Fans ramp up at
# IDLE_TEMP_OFF + HYSTERESIS_C to avoid toggling.
IDLE_TEMP_OFF = 38

# Minimum duty cycle. BMC rejects below 20%, and some fans stutter
# below ~40% on splitters. Set to your fans' smooth-running floor.
MIN_DUTY = 40

# Hysteresis: must drop this many degrees below peak before lowering duty.
# Prevents fans from toggling when temp oscillates around a threshold.
HYSTERESIS_C = 5

# Channel configuration: which IPMI channels to control (0-indexed).
# FAN1 (channel 0) is typically CPU — excluded by default.
# Set the channels where your GPU-cooling chassis fans are plugged in.
# Use --channels CLI arg to override without editing this file.
GPU_FAN_CHANNELS = [5]  # FAN6 = channel 5

# IPMI command templates (ASRock Rack AST2600 OEM)
# These are the confirmed working commands for AST2600-based boards.
# For older AST2500 boards, see README.md for alternative commands.
IPMI_CMD_SET_MODE = ["ipmitool", "raw", "0x3a", "0xd0", "0x11"]
IPMI_CMD_SET_DUTY = ["ipmitool", "raw", "0x3a", "0xd0", "0x0e"]
IPMI_CMD_READ_MODE = ["ipmitool", "raw", "0x3a", "0xd0", "0x12"]
IPMI_CMD_READ_DUTY = ["ipmitool", "raw", "0x3a", "0xd0", "0x0f"]

NUM_CHANNELS = 16

# Max duty decrease per poll cycle — prevents audible fan speed jumps
MAX_RAMP_DOWN = 5

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("gpu-fan-control")

# ---------------------------------------------------------------------------
# IPMI helpers
# ---------------------------------------------------------------------------

def ipmi_run(cmd, dry_run=False):
    """Run an ipmitool command. Returns stdout or None on error."""
    if dry_run:
        log.info("DRY-RUN: %s", " ".join(cmd))
        return None
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            # Retry once on "unexpected ID" (known ipmitool race condition)
            if "unexpected ID" in stderr:
                log.warning("IPMI unexpected ID, retrying...")
                time.sleep(1)
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if result.returncode != 0:
                    log.error("IPMI retry failed: %s", result.stderr.strip())
                    return None
            else:
                log.error("IPMI error: %s", stderr)
                return None
        return result.stdout.strip()
    except subprocess.TimeoutExpired:
        log.error("IPMI command timed out: %s", " ".join(cmd))
        return None
    except FileNotFoundError:
        log.error("ipmitool not found")
        return None


def build_mode_cmd(channels, mode_manual=True):
    """Build mode command: set specified channels to manual (0x02), rest unchanged."""
    current = ipmi_read_mode()
    if current is None:
        modes = [0x00] * NUM_CHANNELS
    else:
        modes = list(current)

    for ch in channels:
        modes[ch] = 0x02 if mode_manual else 0x01

    return IPMI_CMD_SET_MODE + [f"0x{m:02x}" for m in modes]


def build_duty_cmd(channels, duty_pct):
    """Build duty command: set specified channels to duty, rest to current value."""
    current = ipmi_read_duty()
    if current is None:
        duties = [0x1e] * NUM_CHANNELS  # fallback 30%
    else:
        duties = list(current)

    duty_hex = max(0, min(100, duty_pct))
    for ch in channels:
        duties[ch] = duty_hex

    return IPMI_CMD_SET_DUTY + [f"0x{d:02x}" for d in duties]


def ipmi_read_mode():
    """Read current fan mode for all channels. Returns list of ints or None."""
    out = ipmi_run(IPMI_CMD_READ_MODE)
    if out is None:
        return None
    try:
        return [int(x, 16) for x in out.split()]
    except ValueError:
        log.error("Failed to parse mode: %s", out)
        return None


def ipmi_read_duty():
    """Read current fan duty for all channels. Returns list of ints or None."""
    out = ipmi_run(IPMI_CMD_READ_DUTY)
    if out is None:
        return None
    try:
        return [int(x, 16) for x in out.split()]
    except ValueError:
        log.error("Failed to parse duty: %s", out)
        return None


def set_fan_mode(channels, manual=True, dry_run=False):
    """Set fan channels to manual or auto mode."""
    cmd = build_mode_cmd(channels, mode_manual=manual)
    ipmi_run(cmd, dry_run=dry_run)


def set_fan_duty(channels, duty_pct, dry_run=False):
    """Set fan duty percentage on specified channels."""
    cmd = build_duty_cmd(channels, duty_pct)
    ipmi_run(cmd, dry_run=dry_run)


def restore_auto(channels, dry_run=False):
    """Restore specified channels to auto fan mode."""
    log.info("Restoring channels %s to auto mode", channels)
    set_fan_mode(channels, manual=False, dry_run=dry_run)

# ---------------------------------------------------------------------------
# GPU temp reading
# ---------------------------------------------------------------------------

def get_gpu_temps():
    """Read GPU temperatures via nvidia-smi. Returns list of temps in C."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            log.error("nvidia-smi error: %s", result.stderr.strip())
            return None
        temps = []
        for line in result.stdout.strip().splitlines():
            line = line.strip()
            if line:
                temps.append(int(line))
        return temps if temps else None
    except (subprocess.TimeoutExpired, FileNotFoundError, ValueError) as e:
        log.error("Failed to read GPU temps: %s", e)
        return None


def gpus_have_active_processes():
    """Check if any GPU compute/graphics processes are running."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return False
        return bool(result.stdout.strip())
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False

# ---------------------------------------------------------------------------
# Fan curve logic
# ---------------------------------------------------------------------------

def interpolate_duty(temp_c):
    """Given a temperature, return the target duty percent from FAN_CURVE."""
    if temp_c <= FAN_CURVE[0][0]:
        return FAN_CURVE[0][1]
    if temp_c >= FAN_CURVE[-1][0]:
        return FAN_CURVE[-1][1]

    for i in range(len(FAN_CURVE) - 1):
        t0, d0 = FAN_CURVE[i]
        t1, d1 = FAN_CURVE[i + 1]
        if t0 <= temp_c <= t1:
            frac = (temp_c - t0) / (t1 - t0)
            return int(d0 + frac * (d1 - d0))

    return FAN_CURVE[-1][1]


def apply_hysteresis(target_duty, current_duty, current_temp, last_peak_temp):
    """Only allow duty to decrease if temp has dropped by HYSTERESIS_C from peak.
    When allowed, ramp down gradually (MAX_RAMP_DOWN per cycle)."""
    if target_duty >= current_duty:
        # Ramping up — always allow, update peak
        return target_duty, max(current_temp, last_peak_temp)
    else:
        # Want to ramp down — check hysteresis
        if current_temp <= last_peak_temp - HYSTERESIS_C:
            # Allowed to ramp down, but do it gradually
            new_duty = max(target_duty, current_duty - MAX_RAMP_DOWN)
            # Reset peak to current temp once we start ramping down
            return new_duty, current_temp
        else:
            return current_duty, last_peak_temp

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="GPU-temp fan control daemon for ASRock Rack")
    parser.add_argument("--dry-run", action="store_true", help="Log but don't send IPMI commands")
    parser.add_argument("--restore", action="store_true", help="Restore auto mode and exit")
    parser.add_argument("--poll-interval", type=int, default=POLL_INTERVAL, help="Seconds between polls")
    parser.add_argument("--channels", type=str, default=None,
                        help="Comma-separated fan channels to control (0-indexed), e.g. '5' or '1,5'")
    args = parser.parse_args()

    channels = GPU_FAN_CHANNELS
    if args.channels:
        channels = [int(x.strip()) for x in args.channels.split(",")]

    if args.restore:
        restore_auto(channels, dry_run=args.dry_run)
        return

    # Verify tools exist
    for tool in ["ipmitool", "nvidia-smi"]:
        if subprocess.run(["which", tool], capture_output=True).returncode != 0:
            log.error("%s not found in PATH", tool)
            sys.exit(1)

    # Signal handlers — restore auto on exit
    def on_exit(signum, frame):
        sig_name = signal.Signals(signum).name
        log.info("Caught %s, restoring auto fan mode...", sig_name)
        restore_auto(channels, dry_run=args.dry_run)
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_exit)
    signal.signal(signal.SIGINT, on_exit)

    # Switch to manual mode
    log.info("Starting GPU fan control daemon")
    log.info("Channels: %s, poll interval: %ds, hysteresis: %dC",
             channels, args.poll_interval, HYSTERESIS_C)
    log.info("Fan curve: %s", FAN_CURVE)
    set_fan_mode(channels, manual=True, dry_run=args.dry_run)

    current_duty = 0
    fans_on = False
    last_peak_temp = 0
    consecutive_failures = 0
    MAX_FAILURES = 5

    # Start with fans at minimum duty
    set_fan_duty(channels, MIN_DUTY, dry_run=args.dry_run)
    log.info("Fans at minimum (%d%%) — waiting for GPU activity", MIN_DUTY)

    while True:
        temps = get_gpu_temps()

        if temps is None:
            consecutive_failures += 1
            log.warning("GPU temp read failed (%d/%d)", consecutive_failures, MAX_FAILURES)
            if consecutive_failures >= MAX_FAILURES:
                log.error("Too many failures, restoring auto fan mode for safety")
                restore_auto(channels, dry_run=args.dry_run)
                sys.exit(1)
            time.sleep(POLL_INTERVAL_IDLE)
            continue

        consecutive_failures = 0
        max_temp = max(temps)
        gpu_active = gpus_have_active_processes()

        if not fans_on:
            if gpu_active or max_temp > IDLE_TEMP_OFF + HYSTERESIS_C:
                fans_on = True
                target_duty = max(MIN_DUTY, interpolate_duty(max_temp))
                log.info("Fans RAMP — %s, temps=%s max=%dC, duty: %d%% -> %d%%",
                         "GPU active" if gpu_active else f"temp > {IDLE_TEMP_OFF + HYSTERESIS_C}C",
                         temps, max_temp, current_duty, target_duty)
                set_fan_duty(channels, target_duty, dry_run=args.dry_run)
                current_duty = target_duty
                last_peak_temp = max_temp
            else:
                log.info("Idle — temps=%s max=%dC, fans at min %d%%", temps, max_temp, MIN_DUTY)
        else:
            if not gpu_active and max_temp <= IDLE_TEMP_OFF:
                fans_on = False
                log.info("Fans IDLE — no GPU processes, temps=%s max=%dC <= %dC, duty -> %d%%",
                         temps, max_temp, IDLE_TEMP_OFF, MIN_DUTY)
                set_fan_duty(channels, MIN_DUTY, dry_run=args.dry_run)
                current_duty = MIN_DUTY
                last_peak_temp = 0
            else:
                target_duty = max(MIN_DUTY, interpolate_duty(max_temp))
                new_duty, last_peak_temp = apply_hysteresis(
                    target_duty, current_duty, max_temp, last_peak_temp
                )
                if new_duty != current_duty:
                    log.info("GPU temps: %s, max=%dC, duty: %d%% -> %d%%",
                             temps, max_temp, current_duty, new_duty)
                    set_fan_duty(channels, new_duty, dry_run=args.dry_run)
                    current_duty = new_duty
                else:
                    log.info("GPU temps: %s, max=%dC, duty: %d%%",
                             temps, max_temp, current_duty)

        interval = args.poll_interval if fans_on else POLL_INTERVAL_IDLE
        time.sleep(interval)


if __name__ == "__main__":
    main()
