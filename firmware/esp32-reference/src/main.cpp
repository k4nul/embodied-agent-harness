#include <Arduino.h>
#include <ArduinoJson.h>
#include <esp_task_wdt.h>

#include "eah_config.h"

#if !EAH_SIMULATION_MODE
#include <ESP32Servo.h>
Servo servo;
#endif

namespace {

bool estopLatched = false;
bool ledOn = false;
bool motionActive = false;
bool actuatorsArmed = false;
float servoAngleDeg = 90.0F;
float simulatedDistanceM = 1.2F;
uint32_t stateRevision = 1;
uint32_t lastValidCommandMs = 0;
uint32_t lastHeartbeatMs = 0;
uint32_t resetPressedSinceMs = 0;
String receiveBuffer;
bool discardingOversizedFrame = false;
String recentRequestIds[EAH_DUPLICATE_CACHE_SIZE];
size_t recentRequestIndex = 0;

void writeCanonical(JsonVariantConst value, String &output, bool omitCrcAtThisLevel = false);

void writeJsonString(const char *value, String &output) {
  static const char hexadecimal[] = "0123456789abcdef";
  output += '"';
  for (const unsigned char *cursor = reinterpret_cast<const unsigned char *>(value);
       *cursor != '\0'; ++cursor) {
    const unsigned char character = *cursor;
    switch (character) {
      case '"': output += "\\\""; break;
      case '\\': output += "\\\\"; break;
      case '\b': output += "\\b"; break;
      case '\f': output += "\\f"; break;
      case '\n': output += "\\n"; break;
      case '\r': output += "\\r"; break;
      case '\t': output += "\\t"; break;
      default:
        if (character < 0x20U) {
          output += "\\u00";
          output += hexadecimal[(character >> 4U) & 0x0FU];
          output += hexadecimal[character & 0x0FU];
        } else {
          output += static_cast<char>(character);
        }
    }
  }
  output += '"';
}

void writeCanonicalObject(JsonObjectConst object, String &output, bool omitCrc) {
  const char *keys[32];
  size_t keyCount = 0;
  for (JsonPairConst entry : object) {
    if (omitCrc && strcmp(entry.key().c_str(), "crc32") == 0) {
      continue;
    }
    if (keyCount < 32) {
      keys[keyCount++] = entry.key().c_str();
    }
  }
  for (size_t i = 0; i < keyCount; ++i) {
    for (size_t j = i + 1; j < keyCount; ++j) {
      if (strcmp(keys[i], keys[j]) > 0) {
        const char *temporary = keys[i];
        keys[i] = keys[j];
        keys[j] = temporary;
      }
    }
  }
  output += '{';
  for (size_t i = 0; i < keyCount; ++i) {
    if (i != 0) {
      output += ',';
    }
    writeJsonString(keys[i], output);
    output += ':';
    writeCanonical(object[keys[i]], output, false);
  }
  output += '}';
}

void writeCanonical(JsonVariantConst value, String &output, bool omitCrcAtThisLevel) {
  if (value.is<JsonObjectConst>()) {
    writeCanonicalObject(value.as<JsonObjectConst>(), output, omitCrcAtThisLevel);
    return;
  }
  if (value.is<JsonArrayConst>()) {
    output += '[';
    bool first = true;
    for (JsonVariantConst item : value.as<JsonArrayConst>()) {
      if (!first) {
        output += ',';
      }
      first = false;
      writeCanonical(item, output, false);
    }
    output += ']';
    return;
  }
  String serialized;
  serializeJson(value, serialized);
  output += serialized;
}

uint32_t crc32Bytes(const uint8_t *data, size_t length) {
  uint32_t crc = 0xFFFFFFFFU;
  for (size_t index = 0; index < length; ++index) {
    crc ^= data[index];
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc = (crc >> 1U) ^ (0xEDB88320U & (0U - (crc & 1U)));
    }
  }
  return crc ^ 0xFFFFFFFFU;
}

String calculateFrameCrc(JsonDocument &document) {
  String canonical;
  writeCanonical(document.as<JsonVariantConst>(), canonical, true);
  const uint32_t crc = crc32Bytes(
      reinterpret_cast<const uint8_t *>(canonical.c_str()), canonical.length());
  char formatted[9];
  snprintf(formatted, sizeof(formatted), "%08lx", static_cast<unsigned long>(crc));
  return String(formatted);
}

bool validCrc(JsonDocument &document) {
  if (document.as<JsonObjectConst>().size() > 32) {
    return false;
  }
  JsonVariantConst arguments = document["args"];
  if (arguments.is<JsonObjectConst>() && arguments.as<JsonObjectConst>().size() > 16) {
    return false;
  }
  JsonVariant crcValue = document["crc32"];
  if (!crcValue.is<const char *>()) {
    return false;
  }
  const String supplied = crcValue.as<String>();
  if (supplied.length() != 8) {
    return false;
  }
  return supplied == calculateFrameCrc(document);
}

void sendFrame(JsonDocument &document) {
  document.remove("crc32");
  document["crc32"] = calculateFrameCrc(document);
  serializeJson(document, Serial);
  Serial.write('\n');
}

void stopActuators() {
  motionActive = false;
  actuatorsArmed = false;
  digitalWrite(EAH_LED_PIN, LOW);
  ledOn = false;
#if !EAH_SIMULATION_MODE
  servo.detach();
#endif
  ++stateRevision;
}

void latchEmergencyStop() {
  stopActuators();
  estopLatched = true;
  ++stateRevision;
}

void resetEmergencyStopFromPhysicalControl() {
  stopActuators();
  estopLatched = false;
#if !EAH_SIMULATION_MODE
  servo.attach(EAH_SERVO_PIN);
  servo.write(static_cast<int>(servoAngleDeg));
#endif
  ++stateRevision;
}

bool seenRequestId(const String &requestId) {
  for (const String &recent : recentRequestIds) {
    if (recent.length() > 0 && recent == requestId) {
      return true;
    }
  }
  recentRequestIds[recentRequestIndex] = requestId;
  recentRequestIndex = (recentRequestIndex + 1) % EAH_DUPLICATE_CACHE_SIZE;
  return false;
}

float readDistanceMeters() {
#if EAH_SIMULATION_MODE
  return simulatedDistanceM;
#else
  digitalWrite(EAH_DISTANCE_TRIGGER_PIN, LOW);
  delayMicroseconds(2);
  digitalWrite(EAH_DISTANCE_TRIGGER_PIN, HIGH);
  delayMicroseconds(10);
  digitalWrite(EAH_DISTANCE_TRIGGER_PIN, LOW);
  const unsigned long duration = pulseIn(EAH_DISTANCE_ECHO_PIN, HIGH, 30000UL);
  if (duration == 0) {
    return -1.0F;
  }
  return static_cast<float>(duration) * 0.0001715F;
#endif
}

void fillState(JsonObject state) {
  state["online"] = true;
  state["controller_ready"] = !estopLatched;
  state["estop_latched"] = estopLatched;
  state["motion_state"] = motionActive ? "MOVING" : "IDLE";
  state["led_on"] = ledOn;
  state["servo_angle_deg"] = servoAngleDeg;
  state["distance_m"] = readDistanceMeters();
  state["servo_healthy"] = true;
  state["distance_sensor_healthy"] = state["distance_m"].as<float>() >= 0.0F;
  state["firmware_version"] = EAH_FIRMWARE_VERSION;
  state["simulation_mode"] = static_cast<bool>(EAH_SIMULATION_MODE);
}

void sendTelemetry() {
  StaticJsonDocument<768> response;
  response["v"] = EAH_PROTOCOL_VERSION;
  response["type"] = "telemetry";
  response["state_revision"] = stateRevision;
  fillState(response.createNestedObject("state"));
  sendFrame(response);
}

void sendError(uint32_t sequence, const String &requestId, const char *code,
               const char *message) {
  StaticJsonDocument<512> response;
  response["v"] = EAH_PROTOCOL_VERSION;
  response["type"] = "response";
  response["seq"] = sequence;
  response["request_id"] = requestId;
  response["ok"] = false;
  response["error_code"] = code;
  response["error"] = message;
  sendFrame(response);
}

void handleCommand(JsonDocument &request) {
  if (!request["seq"].is<uint32_t>() || !request["request_id"].is<const char *>() ||
      !request["operation"].is<const char *>() || !request["args"].is<JsonObject>()) {
    sendError(0U, "", "INVALID_ARGUMENTS", "command field types are invalid");
    return;
  }
  const uint32_t sequence = request["seq"] | 0U;
  const String requestId = request["request_id"] | "";
  const String operation = request["operation"] | "";
  JsonObject arguments = request["args"].as<JsonObject>();
  if (requestId.length() == 0 || operation.length() == 0 || arguments.isNull()) {
    sendError(sequence, requestId, "INVALID_ARGUMENTS", "required command fields missing");
    return;
  }
  if (seenRequestId(requestId)) {
    sendError(sequence, requestId, "DUPLICATE_REQUEST", "request_id was already handled");
    return;
  }
  lastValidCommandMs = millis();
  StaticJsonDocument<768> response;
  response["v"] = EAH_PROTOCOL_VERSION;
  response["type"] = "response";
  response["seq"] = sequence;
  response["request_id"] = requestId;
  response["ok"] = true;
  JsonObject result = response.createNestedObject("result");

  if (operation == "get_state") {
    fillState(result);
  } else if (operation == "read_distance") {
    const float distance = readDistanceMeters();
    if (distance < 0.0F) {
      sendError(sequence, requestId, "PRECONDITION_FAILED", "distance sensor timeout");
      return;
    }
    result["distance_m"] = distance;
  } else if (operation == "stop_all") {
    stopActuators();
    result["stopped"] = true;
  } else if (operation == "emergency_stop") {
    latchEmergencyStop();
    result["stopped"] = true;
    result["estop_latched"] = true;
#if EAH_SIMULATION_MODE && EAH_ALLOW_SIM_ESTOP_RESET
  } else if (operation == "simulation_reset_estop") {
    resetEmergencyStopFromPhysicalControl();
    result["estop_latched"] = false;
#endif
  } else if (estopLatched) {
    sendError(sequence, requestId, "ESTOP_LATCHED", "actuator command rejected while latched");
    return;
  } else if (operation == "set_led") {
    if (!arguments["state"].is<bool>()) {
      sendError(sequence, requestId, "INVALID_ARGUMENTS", "state must be boolean");
      return;
    }
    ledOn = arguments["state"].as<bool>();
    digitalWrite(EAH_LED_PIN, ledOn ? HIGH : LOW);
    actuatorsArmed = ledOn;
    ++stateRevision;
    result["on"] = ledOn;
  } else if (operation == "set_servo_angle") {
    if (!arguments["angle_deg"].is<float>() && !arguments["angle_deg"].is<int>()) {
      sendError(sequence, requestId, "INVALID_ARGUMENTS", "angle_deg must be numeric");
      return;
    }
    const float requestedAngle = arguments["angle_deg"].as<float>();
    if (requestedAngle < 0.0F || requestedAngle > 180.0F) {
      sendError(sequence, requestId, "INVALID_ARGUMENTS", "angle_deg outside 0..180");
      return;
    }
    motionActive = true;
    actuatorsArmed = true;
    servoAngleDeg = constrain(requestedAngle, 0.0F, 180.0F);
#if !EAH_SIMULATION_MODE
    if (!servo.attached()) {
      servo.attach(EAH_SERVO_PIN);
    }
    servo.write(static_cast<int>(servoAngleDeg));
#endif
    motionActive = false;
    ++stateRevision;
    result["angle_deg"] = servoAngleDeg;
  } else {
    sendError(sequence, requestId, "UNSUPPORTED_OPERATION", "unknown operation");
    return;
  }
  sendFrame(response);
  sendTelemetry();
}

void processLine(const String &line) {
  if (line.length() == 0 || line.length() > EAH_MAX_FRAME_BYTES) {
    return;
  }
  StaticJsonDocument<EAH_MAX_FRAME_BYTES> request;
  const DeserializationError error = deserializeJson(request, line);
  if (error || request["v"] != EAH_PROTOCOL_VERSION) {
    return;
  }
  if (!validCrc(request)) {
    return;
  }
  if (request["type"] == "heartbeat") {
    lastValidCommandMs = millis();
    StaticJsonDocument<192> heartbeat;
    heartbeat["v"] = EAH_PROTOCOL_VERSION;
    heartbeat["type"] = "heartbeat";
    heartbeat["uptime_ms"] = millis();
    heartbeat["estop_latched"] = estopLatched;
    sendFrame(heartbeat);
    return;
  }
  if (request["type"] != "command") {
    return;
  }
  handleCommand(request);
}

void serviceSerial() {
  while (Serial.available() > 0) {
    const char received = static_cast<char>(Serial.read());
    if (received == '\n') {
      if (!discardingOversizedFrame) {
        processLine(receiveBuffer);
      }
      receiveBuffer = "";
      discardingOversizedFrame = false;
    } else if (received != '\r') {
      if (discardingOversizedFrame) {
        continue;
      }
      if (receiveBuffer.length() < EAH_MAX_FRAME_BYTES) {
        receiveBuffer += received;
      } else {
        receiveBuffer = "";
        discardingOversizedFrame = true;
      }
    }
  }
}

void servicePhysicalSafety() {
  if (digitalRead(EAH_ESTOP_PIN) == LOW && !estopLatched) {
    latchEmergencyStop();
  }
  if (estopLatched && digitalRead(EAH_ESTOP_RESET_PIN) == LOW) {
    if (resetPressedSinceMs == 0) {
      resetPressedSinceMs = millis();
    } else if (millis() - resetPressedSinceMs >= EAH_RESET_HOLD_MS) {
      resetEmergencyStopFromPhysicalControl();
      resetPressedSinceMs = 0;
    }
  } else {
    resetPressedSinceMs = 0;
  }
}

}  // namespace

void setup() {
  pinMode(EAH_LED_PIN, OUTPUT);
  pinMode(EAH_ESTOP_PIN, INPUT_PULLUP);
  pinMode(EAH_ESTOP_RESET_PIN, INPUT_PULLUP);
  pinMode(EAH_DISTANCE_TRIGGER_PIN, OUTPUT);
  pinMode(EAH_DISTANCE_ECHO_PIN, INPUT);
  digitalWrite(EAH_LED_PIN, LOW);
  Serial.begin(EAH_SERIAL_BAUD);
  receiveBuffer.reserve(EAH_MAX_FRAME_BYTES);
#if !EAH_SIMULATION_MODE
  servo.attach(EAH_SERVO_PIN);
  servo.write(static_cast<int>(servoAngleDeg));
#endif
  esp_task_wdt_init(5, true);
  esp_task_wdt_add(nullptr);
  lastValidCommandMs = millis();
  lastHeartbeatMs = millis();
  sendTelemetry();
}

void loop() {
  esp_task_wdt_reset();
  servicePhysicalSafety();
  serviceSerial();
  const uint32_t now = millis();
  if (actuatorsArmed && now - lastValidCommandMs > EAH_COMMAND_WATCHDOG_MS) {
    stopActuators();
  }
  if (now - lastHeartbeatMs >= EAH_HEARTBEAT_INTERVAL_MS) {
    StaticJsonDocument<192> heartbeat;
    heartbeat["v"] = EAH_PROTOCOL_VERSION;
    heartbeat["type"] = "heartbeat";
    heartbeat["uptime_ms"] = now;
    heartbeat["estop_latched"] = estopLatched;
    sendFrame(heartbeat);
    lastHeartbeatMs = now;
  }
  delay(2);
}
