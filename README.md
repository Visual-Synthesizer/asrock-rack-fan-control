# ASRock Rack GPU Fan Control

GPU-temperature-based fan control daemon for ASRock Rack motherboards with AST2600 BMC.

Polls GPU temperatures via `nvidia-smi` and adjusts chassis fan speed via IPMI raw commands. Fans stay at minimum duty when GPUs are idle, and ramp up based on a configurable fan curve when GPU compute processes are detected.

## Tested Hardware

- ASRock Rack B650D4U-2L2T/BCM (BMC firmware 5.02, ASPEED AST2600)

Should work on other ASRock Rack boards with AST2600 BMC. Older AST2500 boards use different IPMI commands (see below).

## Features

- Configurable fan curve with linear interpolation between points
- GPU process detection — fans stay at minimum when no compute workloads are running
- Hysteresis to prevent fan speed oscillation
- Automatic restore to BMC auto mode on exit, crash, or repeated nvidia-smi failures
- Per-channel control — only manages the fan headers you specify, leaves CPU fan alone
- Dry-run mode for testing without sending IPMI commands
- Handles ipmitool "unexpected ID" race condition with automatic retry

## Requirements

- Python 3.6+
- `ipmitool`
- `nvidia-smi` (NVIDIA driver)
- Root privileges (for ipmitool)

## Quick Start

```bash
# Test without sending IPMI commands
sudo python3 gpu-fan-control.py --dry-run

# Run for real (Ctrl+C restores auto fan mode)
sudo python3 gpu-fan-control.py

# Control specific fan channels (0-indexed, e.g. FAN6 = channel 5)
sudo python3 gpu-fan-control.py --channels 1,5

# Restore auto fan mode
sudo python3 gpu-fan-control.py --restore
```

## Configuration

Edit the constants at the top of `gpu-fan-control.py`:

| Setting | Default | Description |
|---|---|---|
| `FAN_CURVE` | 40C/40% to 80C/100% | Temperature-to-duty mapping points |
| `IDLE_TEMP_OFF` | 38 | Temp threshold below which fans drop to minimum |
| `MIN_DUTY` | 40 | Minimum duty cycle (BMC rejects below ~20%, some fans stutter below ~40%) |
| `HYSTERESIS_C` | 5 | Degrees below peak before allowing duty decrease |
| `MAX_RAMP_DOWN` | 5 | Max duty decrease per poll cycle (prevents audible jumps) |
| `GPU_FAN_CHANNELS` | [5] | Fan channels to control (0-indexed) |
| `POLL_INTERVAL` | 15 | Seconds between temperature polls (active) |
| `POLL_INTERVAL_IDLE` | 60 | Seconds between temperature polls (idle) |

### Fan Curve

The default fan curve:

| GPU Temp | Fan Duty |
|---|---|
| < 40C (idle) | 40% (minimum) |
| 40C | 40% |
| 50C | 50% |
| 60C | 65% |
| 70C | 80% |
| 75C | 90% |
| 80C+ | 100% |

Values between points are linearly interpolated.

### Finding Your Fan Channels

Fan headers map to channels 0-6 (FAN1-FAN7). To identify which channel your fans are on:

```bash
# See which fans are detected
sudo ipmitool sensor list | grep -i fan

# FAN1 (channel 0) is typically CPU
# FAN2-FAN7 (channels 1-6) are chassis fans
```

## Systemd Service

```bash
# Copy files
sudo mkdir -p /opt/gpu-fan-control
sudo cp gpu-fan-control.py /opt/gpu-fan-control/
sudo cp gpu-fan-control.service /etc/systemd/system/

# Edit service file if you installed to a different path
sudo systemctl daemon-reload
sudo systemctl enable --now gpu-fan-control

# Check status
sudo systemctl status gpu-fan-control
sudo journalctl -u gpu-fan-control -f
```

## IPMI Command Reference

Confirmed working raw commands for ASRock Rack boards with **AST2600** BMC.

All commands use OEM NetFn `0x3a` with subcommand prefix `0xd0`.

### Read Commands

```bash
# Read current fan mode (16 channels)
# Returns: 0x00=disabled, 0x01=auto, 0x02=manual
sudo ipmitool raw 0x3a 0xd0 0x12

# Read current fan duty (16 channels)
# Returns: hex values 0x00-0x64 (0-100%)
sudo ipmitool raw 0x3a 0xd0 0x0f
```

### Write Commands

```bash
# Set fan mode (16 channel values required)
# 0x01=auto, 0x02=manual
# Example: set channels 0-6 to manual, rest disabled
sudo ipmitool raw 0x3a 0xd0 0x11 0x02 0x02 0x02 0x02 0x02 0x02 0x02 0x00 0x00 0x00 0x00 0x00 0x00 0x00 0x00 0x00

# Set fan duty (16 channel values, must be in manual mode first)
# Values are duty percent in hex: 0x14=20%, 0x32=50%, 0x64=100%
# Example: all channels to 50%
sudo ipmitool raw 0x3a 0xd0 0x0e 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32 0x32

# Restore all channels to auto mode
sudo ipmitool raw 0x3a 0xd0 0x11 0x01 0x01 0x01 0x01 0x01 0x01 0x01 0x00 0x00 0x00 0x00 0x00 0x00 0x00 0x00 0x00
```

### Duty Cycle Hex Values

| Duty % | Hex |
|---|---|
| 20% | 0x14 |
| 30% | 0x1e |
| 40% | 0x28 |
| 50% | 0x32 |
| 60% | 0x3c |
| 70% | 0x46 |
| 80% | 0x50 |
| 90% | 0x5a |
| 100% | 0x64 |

### Important Notes

- **Minimum duty**: BMC rejects duty values below ~20% (0x14). Setting 0% returns "Invalid data field in request".
- **Must set manual mode first**: Duty commands have no effect while in auto mode.
- **16 values required**: Even though boards typically have 7 physical headers (FAN1-FAN7), all commands require 16 channel values. Unused channels are padded.
- **BMC thermal override**: The BMC may override manual settings if a critical temperature threshold is reached.
- **Settings don't persist**: Manual mode and duty values reset on BMC reboot or AC power cycle.
- **"Unexpected ID" errors**: ipmitool occasionally throws "Received a response with unexpected ID" — just retry the command.

### AST2500 Commands (Older Boards)

For older ASRock Rack boards with AST2500 BMC (e.g., some ROMED8-2T variants):

```bash
# Set fan duty (8 channels)
sudo ipmitool raw 0x3a 0x01 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64

# Read fan mode
sudo ipmitool raw 0x3a 0xd7

# Read fan duty
sudo ipmitool raw 0x3a 0xda

# Set manual mode (16 channels)
sudo ipmitool raw 0x3a 0xd8 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1 0x1

# Set duty (16 channels, after manual mode)
sudo ipmitool raw 0x3a 0xd6 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64 0x64
```

### 3-Pin vs 4-Pin Fans

- **4-pin PWM fans**: Full duty cycle range, recommended
- **3-pin DC fans**: Limited response to duty changes — BMC modulates voltage instead of PWM signal, resulting in narrow RPM range

## How It Works

1. On startup, switches specified fan channels to manual IPMI mode
2. Sets fans to minimum duty (20%)
3. Every 15 seconds:
   - Reads GPU temperatures via nvidia-smi
   - Checks for active GPU compute processes
   - If no processes and temp below threshold: fans stay at minimum
   - If processes detected or temp exceeds threshold: ramp fans per curve
   - Hysteresis prevents rapid duty changes from small temp fluctuations
4. On SIGTERM/SIGINT: restores auto fan mode before exiting
5. On 5 consecutive nvidia-smi failures: restores auto mode and exits (safety fallback)

## License

MIT
