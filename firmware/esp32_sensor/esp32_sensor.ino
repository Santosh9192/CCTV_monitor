/*
 * Smart CCTV AI - ESP32 Sensor / Actuator Node
 * --------------------------------------------
 * Publishes PIR motion and door-contact events to the site MQTT broker,
 * reports online/offline via Last Will, and listens for siren commands.
 *
 * Wiring (ESP32 DevKit):
 *   PIR sensor OUT   -> GPIO 27   (3.3V logic; use 5V VCC on most HC-SR501)
 *   Reed switch      -> GPIO 25   (to GND; uses INPUT_PULLUP)
 *   Relay IN         -> GPIO 26   (drives siren / strobe)
 *   Status LED       -> GPIO 2    (onboard)
 *
 * Libraries (Arduino IDE -> Library Manager):
 *   - PubSubClient by Nick O'Leary
 *
 * Board: "ESP32 Dev Module". Set the four values in CONFIG below.
 */

#include <WiFi.h>
#include <PubSubClient.h>

// ================= CONFIG =================

const char* WIFI_SSID     = "YOUR_WIFI";
const char* WIFI_PASSWORD = "YOUR_PASSWORD";

const char* MQTT_HOST = "192.168.1.50";   // IP of the PC running Smart CCTV AI
const int   MQTT_PORT = 1883;
const char* MQTT_USER = "";               // leave empty for anonymous
const char* MQTT_PASS = "";

const char* SITE_ID   = "site1";
const char* DEVICE_ID = "pir1";           // must be unique per device
const char* DEVICE_TYPE = "pir";          // pir | door | siren
const char* DEVICE_NAME = "Hallway PIR";

// ================= PINS ===================

const int PIR_PIN    = 27;
const int DOOR_PIN   = 25;
const int RELAY_PIN  = 26;
const int LED_PIN    = 2;

const unsigned long MOTION_HOLD_MS = 5000;    // keep PIR high this long
const unsigned long HEARTBEAT_MS   = 15000;   // status publish interval

// ================= STATE ==================

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

String baseTopic;
String statusTopic;
String eventTopic;
String cmdTopic;

unsigned long lastHeartbeat = 0;
unsigned long lastMotion = 0;
unsigned long sirenOffAt = 0;

bool sirenOn = false;
bool lastDoorState = false;

// ================= HELPERS ================

void publishStatus(bool online) {
  String payload = String("{\"online\":") + (online ? "true" : "false") +
                   ",\"type\":\"" + DEVICE_TYPE +
                   "\",\"name\":\"" + DEVICE_NAME +
                   "\",\"firmware\":\"esp32-1.0\"" +
                   ",\"rssi\":" + String(WiFi.RSSI()) + "}";

  mqtt.publish(statusTopic.c_str(), payload.c_str(), true);
}

void publishEvent(const char* type, const char* severity) {
  String payload = String("{\"type\":\"") + type +
                   "\",\"value\":1,\"severity\":\"" + severity + "\"}";

  mqtt.publish(eventTopic.c_str(), payload.c_str(), false);
  Serial.println(String("Event: ") + type);
}

void setSiren(bool on) {
  sirenOn = on;
  digitalWrite(RELAY_PIN, on ? HIGH : LOW);
  Serial.println(on ? "Siren ON" : "Siren OFF");
}

// Minimal JSON field extraction, avoids an extra ArduinoJson dependency.
int jsonInt(const String& json, const char* key, int fallback) {
  int index = json.indexOf(String("\"") + key + "\":");

  if (index < 0) return fallback;

  index += strlen(key) + 3;

  return json.substring(index).toInt();
}

String jsonString(const String& json, const char* key) {
  int index = json.indexOf(String("\"") + key + "\":\"");

  if (index < 0) return "";

  index += strlen(key) + 4;

  int end = json.indexOf("\"", index);

  return json.substring(index, end);
}

void onMessage(char* topic, byte* payload, unsigned int length) {
  String message;

  for (unsigned int i = 0; i < length; i++) {
    message += (char)payload[i];
  }

  String action = jsonString(message, "action");

  int duration = jsonInt(message, "duration", 30);

  Serial.println(String("Command: ") + action);

  if (action == "siren_on" || action == "trigger") {
    setSiren(true);
    sirenOffAt = millis() + (unsigned long)duration * 1000UL;
  } else if (action == "siren_off") {
    setSiren(false);
    sirenOffAt = 0;
  }
}

void connectMqtt() {
  while (!mqtt.connected()) {
    Serial.print("Connecting to MQTT... ");

    bool ok;

    if (strlen(MQTT_USER) > 0) {
      ok = mqtt.connect(DEVICE_ID, MQTT_USER, MQTT_PASS,
                        statusTopic.c_str(), 1, true,
                        "{\"online\":false}");
    } else {
      ok = mqtt.connect(DEVICE_ID, nullptr, nullptr,
                        statusTopic.c_str(), 1, true,
                        "{\"online\":false}");
    }

    if (ok) {
      Serial.println("connected");
      publishStatus(true);
      mqtt.subscribe(cmdTopic.c_str(), 1);
    } else {
      Serial.print("failed, rc=");
      Serial.print(mqtt.state());
      Serial.println(" retrying in 3s");
      delay(3000);
    }
  }
}

// ================= SETUP ==================

void setup() {
  Serial.begin(115200);

  pinMode(PIR_PIN, INPUT);
  pinMode(DOOR_PIN, INPUT_PULLUP);
  pinMode(RELAY_PIN, OUTPUT);
  pinMode(LED_PIN, OUTPUT);

  digitalWrite(RELAY_PIN, LOW);
  digitalWrite(LED_PIN, LOW);

  baseTopic   = String("smartcctv/") + SITE_ID;
  statusTopic = baseTopic + "/devices/" + DEVICE_ID + "/status";
  eventTopic  = baseTopic + "/devices/" + DEVICE_ID + "/event";
  cmdTopic    = baseTopic + "/devices/" + DEVICE_ID + "/cmd";

  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  Serial.print("Connecting to WiFi");

  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }

  Serial.println();
  Serial.print("WiFi connected: ");
  Serial.println(WiFi.localIP());

  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMessage);
  mqtt.setKeepAlive(30);
  mqtt.setBufferSize(512);

  connectMqtt();
}

// ================= LOOP ===================

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    WiFi.reconnect();
    delay(1000);
    return;
  }

  if (!mqtt.connected()) {
    connectMqtt();
  }

  mqtt.loop();

  unsigned long now = millis();

  // PIR motion with hold time (PIR modules stay high for a few seconds).
  if (digitalRead(PIR_PIN) == HIGH) {
    if (now - lastMotion > MOTION_HOLD_MS) {
      lastMotion = now;
      publishEvent("motion", "medium");
      digitalWrite(LED_PIN, HIGH);
    }
  } else if (now - lastMotion > MOTION_HOLD_MS) {
    digitalWrite(LED_PIN, LOW);
  }

  // Door contact edge detection.
  bool doorOpen = (digitalRead(DOOR_PIN) == HIGH);

  if (doorOpen != lastDoorState && now > 2000) {
    lastDoorState = doorOpen;
    publishEvent(doorOpen ? "door_open" : "door_closed",
                 doorOpen ? "high" : "low");
  }

  // Local siren timeout (also enforced by the server).
  if (sirenOn && sirenOffAt > 0 && now >= sirenOffAt) {
    setSiren(false);
    sirenOffAt = 0;
  }

  // Heartbeat keeps last_seen fresh and detects dead links.
  if (now - lastHeartbeat > HEARTBEAT_MS) {
    lastHeartbeat = now;
    publishStatus(true);
  }

  delay(50);
}
