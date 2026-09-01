#pragma once

// Change these trusted build-time pin assignments for the target board.
#define EAH_LED_PIN 2
#define EAH_SERVO_PIN 18
#define EAH_DISTANCE_TRIGGER_PIN 5
#define EAH_DISTANCE_ECHO_PIN 19
#define EAH_ESTOP_PIN 25
#define EAH_ESTOP_RESET_PIN 26

#define EAH_SERIAL_BAUD 115200
#define EAH_HEARTBEAT_INTERVAL_MS 1000
#define EAH_RESET_HOLD_MS 2000
#define EAH_DUPLICATE_CACHE_SIZE 16

#ifndef EAH_SIMULATION_MODE
#define EAH_SIMULATION_MODE 1
#endif

#ifndef EAH_ALLOW_SIM_ESTOP_RESET
#define EAH_ALLOW_SIM_ESTOP_RESET 0
#endif
