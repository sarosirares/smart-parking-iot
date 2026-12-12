#include <Servo.h>
#include <LiquidCrystal.h>
#include <string.h>
#include <stdlib.h>
#include <ctype.h>

// --- Barrier Configuration ---
const uint8_t SERVO_PINS[2] = {52, 53};
const int BARRIER_CLOSED[2] = {0, 0};    // Adjust after calibration
const int BARRIER_OPEN[2]   = {90, 90};  // Adjust after calibration
Servo barriers[2];

// --- Parking Spot LED Configuration ---
struct SpotPins {
  uint8_t red;
  uint8_t green;
  uint8_t blue;
};

const SpotPins SPOTS[4] = {
  {22, 23, 24},  // Spot 0
  {25, 26, 27},  // Spot 1
  {28, 29, 30},  // Spot 2
  {31, 32, 33}   // Spot 3
};

// --- 16x2 Parallel LCD (RS, E, D4, D5, D6, D7) ---
LiquidCrystal lcd(44, 45, 46, 47, 48, 49);

// --- Entry Break-Beam Configuration ---
const uint8_t BEAM_PIN = 2;
const uint8_t IR_EMITTER_PIN = 11;
const unsigned long DEBOUNCE_MS = 150;

bool lastRawBeam = false;
bool beamBroken = false;
bool beamKnown = false;
bool exitKnown = false;
bool exitCandidate = false;
unsigned long lastDebounceTime = 0;

// --- Ultrasonic Configuration (Exit + 4 Spots) ---
const int EXIT_THRESHOLD_CM = 10;   // Car detected if closer than 10 cm
const int SPOT_THRESHOLD_CM = 10;   // Car parked if closer than 10 cm
const int HYSTERESIS_CM     = 3;    // Must clear beyond threshold + 3 cm to reset
const uint8_t CONFIRM_READS = 2;    // Consecutive reads needed to flip state
const unsigned long ULTRASONIC_POLL_MS = 50;  // One sensor per interval
const unsigned long ECHO_TIMEOUT_US = 6000;
const int NO_ECHO_CM = 999;  // Keep the existing DIST diagnostic sentinel

struct UltrasonicSensor {
  uint8_t trigPin;
  uint8_t echoPin;
  int thresholdCm;
  bool isExit;
  int spotId;          // 0-3 for spots, -1 for exit
  bool occupied;
  uint8_t streak;
};

UltrasonicSensor usSensors[5] = {
  {34, 35, EXIT_THRESHOLD_CM, true,  -1, false, 0},  // Exit
  {36, 37, SPOT_THRESHOLD_CM, false,  0, false, 0},  // Spot 0
  {38, 39, SPOT_THRESHOLD_CM, false,  1, false, 0},  // Spot 1
  {40, 41, SPOT_THRESHOLD_CM, false,  2, false, 0},  // Spot 2
  {42, 43, SPOT_THRESHOLD_CM, false,  3, false, 0}   // Spot 3
};

bool spotKnown[4] = {false, false, false, false};
bool spotCandidate[4] = {false, false, false, false};

// --- Serial Receive Buffer ---
const size_t BUF_SIZE = 64;
char rxBuf[BUF_SIZE];
size_t rxIdx = 0;
bool rxOverflow = false;

// --- LCD Helpers ---
void printPaddedLine(uint8_t row, const char* text, size_t len) {
  lcd.setCursor(0, row);
  for (uint8_t i = 0; i < 16; i++) {
    lcd.write(i < len ? text[i] : ' ');
  }
}

void updateLcd(const char* payload) {
  const char* sep = strchr(payload, '|');
  if (sep) {
    printPaddedLine(0, payload, (size_t)(sep - payload));
    printPaddedLine(1, sep + 1, strlen(sep + 1));
  } else {
    printPaddedLine(0, payload, strlen(payload));
    printPaddedLine(1, "", 0);
  }
}

// --- Break-Beam Polling ---
void checkBreakBeam() {
  static unsigned long lastPoll = 0;
  if (millis() - lastPoll < 40) return;  // Poll every 40 ms (25 Hz)
  lastPoll = millis();

  tone(IR_EMITTER_PIN, 38000);
  delayMicroseconds(1500);
  bool raw = (digitalRead(BEAM_PIN) == HIGH);  // HIGH = beam broken
  noTone(IR_EMITTER_PIN);

  if (raw != lastRawBeam) {
    lastDebounceTime = millis();
    lastRawBeam = raw;
  }

  if ((millis() - lastDebounceTime) >= DEBOUNCE_MS && (!beamKnown || raw != beamBroken)) {
    beamKnown = true;
    beamBroken = raw;
    Serial.print("EVT BEAM ");
    Serial.println(beamBroken ? 1 : 0);
  }
}

// --- Ultrasonic Polling ---
int readDistanceCm(uint8_t trigPin, uint8_t echoPin) {
  digitalWrite(trigPin, LOW);
  delayMicroseconds(2);
  digitalWrite(trigPin, HIGH);
  delayMicroseconds(10);
  digitalWrite(trigPin, LOW);

  unsigned long duration = pulseIn(echoPin, HIGH, ECHO_TIMEOUT_US);
  if (duration == 0) return NO_ECHO_CM;
  return (int)(duration * 0.0343f / 2.0f);
}

void publishSpot(const UltrasonicSensor &s) {
  Serial.print("EVT SPOT ");
  Serial.print(s.spotId);
  Serial.print(" ");
  if (spotKnown[s.spotId]) {
    Serial.println(s.occupied ? '1' : '0');
  } else {
    Serial.println('?');
  }
}

void updateParkingSpot(UltrasonicSensor &s, int dist) {
  const int spot = s.spotId;
  // Provisional until the prototype confirms that an empty bay returns a far echo.
  if (dist == NO_ECHO_CM || dist == 0) {
    s.streak = 0;
    if (spotKnown[spot]) {
      spotKnown[spot] = false;
      publishSpot(s);
    }
    return;
  }
  const int threshold = s.thresholdCm + (spotKnown[spot] && s.occupied ? HYSTERESIS_CM : 0);
  const bool detected = dist <= threshold;
  if (spotKnown[spot] && detected == s.occupied) {
    s.streak = 0;
    return;
  }
  if (s.streak == 0 || spotCandidate[spot] != detected) {
    spotCandidate[spot] = detected;
    s.streak = 0;
  }
  if (++s.streak >= CONFIRM_READS) {
    s.occupied = detected;
    spotKnown[spot] = true;
    s.streak = 0;
    publishSpot(s);
  }
}

void checkUltrasonics() {
  static unsigned long lastPollMs = 0;
  static uint8_t idx = 0;

  if (millis() - lastPollMs < ULTRASONIC_POLL_MS) return;
  lastPollMs = millis();

  UltrasonicSensor &s = usSensors[idx];
  int dist = readDistanceCm(s.trigPin, s.echoPin);
  idx = (idx + 1) % 5;

  if (!s.isExit) {
    updateParkingSpot(s, dist);
    return;
  }

  // Provisional: a missing echo provides no evidence the exit lane is clear.
  if (dist == NO_ECHO_CM || dist == 0) {
    s.streak = 0;
    if (exitKnown) {
      exitKnown = false;
      Serial.println("EVT EXIT ?");
    }
    return;
  }
  bool detected = exitKnown && s.occupied
                    ? (dist <= (s.thresholdCm + HYSTERESIS_CM))
                    : (dist <= s.thresholdCm);

  if (!exitKnown || detected != s.occupied) {
    if (s.streak == 0 || exitCandidate != detected) {
      exitCandidate = detected;
      s.streak = 0;
    }
    s.streak++;
    if (s.streak >= CONFIRM_READS) {
      exitKnown = true;
      s.occupied = detected;
      s.streak = 0;

      Serial.print("EVT EXIT ");
      Serial.println(s.occupied ? 1 : 0);
    }
  } else {
    s.streak = 0;
  }

}

// --- Spot LED Control ---
bool setSpotState(int spotId, const char* state) {
  if (spotId < 0 || spotId >= 4) return false;

  uint8_t r = LOW, g = LOW, b = LOW;
  if (strcmp(state, "TAKEN") == 0) {
    r = HIGH;
  } else if (strcmp(state, "FREE") == 0) {
    g = HIGH;
  } else if (strcmp(state, "ASSIGNED") == 0) {
    b = HIGH;
  } else if (strcmp(state, "OFF") == 0) {
    // All LOW
  } else {
    return false;
  }

  digitalWrite(SPOTS[spotId].red, r);
  digitalWrite(SPOTS[spotId].green, g);
  digitalWrite(SPOTS[spotId].blue, b);
  return true;
}

// --- Serial Command Parser ---
void handleCommand(char* line) {
  // Handle LCD first so spaces inside the text aren't split by strtok
  if (strncmp(line, "LCD ", 4) == 0) {
    updateLcd(line + 4);
    Serial.println("OK LCD");
    return;
  }

  char* cmd = strtok(line, " \t");
  if (!cmd) return;

  if (strcmp(cmd, "PING") == 0) {
    Serial.println("PONG");
    return;
  }

  const bool laneSnapshot = strcmp(cmd, "LANES") == 0;
  if (laneSnapshot || strcmp(cmd, "STATE") == 0) {
    const char* requestId = strtok(nullptr, " \t");
    if (!requestId || strlen(requestId) != 8 || strtok(nullptr, " \t")) {
      Serial.println(laneSnapshot ? "ERR LANES_ARGS" : "ERR STATE_ARGS");
      return;
    }
    for (uint8_t i = 0; i < 8; i++) {
      if (!isxdigit((unsigned char)requestId[i])) {
        Serial.println(laneSnapshot ? "ERR LANES_ARGS" : "ERR STATE_ARGS");
        return;
      }
    }
    Serial.print(laneSnapshot ? "OK LANES " : "OK STATE ");
    Serial.print(requestId);
    if (laneSnapshot) {
      Serial.print(" ");
      Serial.print(beamKnown ? (beamBroken ? '1' : '0') : '?');
      Serial.print(" ");
      Serial.println(exitKnown ? (usSensors[0].occupied ? '1' : '0') : '?');
      return;
    }
    for (uint8_t spot = 0; spot < 4; spot++) {
      Serial.print(" ");
      Serial.print(spotKnown[spot] ? (usSensors[spot + 1].occupied ? '1' : '0') : '?');
    }
    Serial.println();
    return;
  }

  if (strcmp(cmd, "DIST") == 0) {
    Serial.print("OK DIST");
    for (int i = 0; i < 5; i++) {
      Serial.print(" ");
      Serial.print(readDistanceCm(usSensors[i].trigPin, usSensors[i].echoPin));
      delay(30);
    }
    Serial.println();
    return;
  }

  if (strcmp(cmd, "B") == 0) {
    char* idStr = strtok(nullptr, " \t");
    char* argStr = strtok(nullptr, " \t");
    if (!idStr || !argStr) {
      Serial.println("ERR B_ARGS");
      return;
    }

    int id = atoi(idStr);
    if (id < 0 || id > 1) {
      Serial.println("ERR BARRIER_ID");
      return;
    }

    int angle;
    if (strcmp(argStr, "OPEN") == 0) {
      angle = BARRIER_OPEN[id];
    } else if (strcmp(argStr, "CLOSE") == 0) {
      angle = BARRIER_CLOSED[id];
    } else if (isdigit(argStr[0])) {
      angle = constrain(atoi(argStr), 0, 180);
    } else {
      Serial.println("ERR BARRIER_VAL");
      return;
    }

    barriers[id].write(angle);
    Serial.print("OK B ");
    Serial.print(id);
    Serial.print(" ");
    Serial.println(angle);
    return;
  }

  if (strcmp(cmd, "SPOT") == 0) {
    char* idStr = strtok(nullptr, " \t");
    char* stateStr = strtok(nullptr, " \t");
    if (!idStr || !stateStr) {
      Serial.println("ERR SPOT_ARGS");
      return;
    }

    int id = atoi(idStr);
    if (!setSpotState(id, stateStr)) {
      Serial.println("ERR SPOT_VAL");
      return;
    }

    Serial.print("OK SPOT ");
    Serial.print(id);
    Serial.print(" ");
    Serial.println(stateStr);
    return;
  }

  if (strcmp(cmd, "ALL") == 0) {
    char* stateStr = strtok(nullptr, " \t");
    if (!stateStr) {
      Serial.println("ERR ALL_ARGS");
      return;
    }

    for (int i = 0; i < 4; i++) {
      if (!setSpotState(i, stateStr)) {
        Serial.println("ERR ALL_VAL");
        return;
      }
    }
    Serial.print("OK ALL ");
    Serial.println(stateStr);
    return;
  }

  Serial.println("ERR UNKNOWN_CMD");
}

void setup() {
  Serial.begin(115200);

  pinMode(BEAM_PIN, INPUT_PULLUP);

  for (int i = 0; i < 2; i++) {
    barriers[i].attach(SERVO_PINS[i]);
    barriers[i].write(BARRIER_CLOSED[i]);
  }

  for (int i = 0; i < 4; i++) {
    pinMode(SPOTS[i].red, OUTPUT);
    pinMode(SPOTS[i].green, OUTPUT);
    pinMode(SPOTS[i].blue, OUTPUT);
    setSpotState(i, "OFF");
  }

  for (int i = 0; i < 5; i++) {
    pinMode(usSensors[i].trigPin, OUTPUT);
    digitalWrite(usSensors[i].trigPin, LOW);
    pinMode(usSensors[i].echoPin, INPUT);
  }

  lcd.begin(16, 2);
  updateLcd("PARKING READY|SENSORS SYNC");

  Serial.println("READY");
}

void loop() {
  checkBreakBeam();
  checkUltrasonics();

  while (Serial.available() > 0) {
    char c = Serial.read();
    if (c == '\r') continue;

    if (c == '\n') {
      rxBuf[rxIdx] = '\0';
      if (!rxOverflow && rxIdx > 0) {
        handleCommand(rxBuf);
      }
      rxIdx = 0;
      rxOverflow = false;
    } else if (rxOverflow) {
      continue;
    } else if (rxIdx < BUF_SIZE - 1) {
      rxBuf[rxIdx++] = c;
    } else {
      rxOverflow = true;
      Serial.println("ERR OVERFLOW");
    }
  }
}
