# ESP32 reference firmware

This PlatformIO project implements the EAH JSONL serial protocol for `esp32dev`. The default
environment is compile-time simulation mode and does not require a servo or HC-SR04.

```bash
platformio run -e esp32dev-sim
platformio run -e esp32dev-hardware
```

Edit `include/eah_config.h` before wiring hardware. The physical E-Stop and reset inputs are
active-low and must be engineered with suitable electrical protection. Serial input can latch
E-Stop but cannot reset it in the hardware build. The development-only simulation build accepts
`simulation_reset_estop`; the gateway never exposes that operation as an AI tool or HTTP API.

This firmware is a reference implementation, not a safety-rated controller. Independent drive
inhibit, current/torque limits, hard limits, collision protection, and certified E-Stop hardware
remain necessary for physical systems.
