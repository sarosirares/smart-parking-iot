#include <string.h>

// Active-high outputs in red, yellow, green order.
const uint8_t LED_PINS[4][3] = {{2, 4, 3}, {5, 7, 6}, {8, 10, 9}, {13, 11, 12}};
const unsigned long LINK_TIMEOUT_MS = 5000;
char frame[32];
uint8_t frameLength = 0;
bool overflow = false;
bool linkActive = false;
unsigned long lastCommandAt = 0;

void setSpot(uint8_t spot, int channel) {
  for (uint8_t i = 0; i < 3; i++) {
    digitalWrite(LED_PINS[spot][i], LOW);
  }
  if (channel >= 0) digitalWrite(LED_PINS[spot][channel], HIGH);
}

void handleCommand(char *line) {
  if (strcmp(line, "PING") == 0) {
    linkActive = true;
    lastCommandAt = millis();
    Serial.println("PONG LED");
    return;
  }
  char *cmd = strtok(line, " ");
  char *spot = strtok(nullptr, " ");
  char *state = strtok(nullptr, " ");
  if (!cmd || strcmp(cmd, "SPOT") != 0 || !spot || strlen(spot) != 1
      || spot[0] < '0' || spot[0] > '3' || !state || strtok(nullptr, " ")) {
    Serial.println("ERR SPOT_ARGS");
    return;
  }
  int channel;
  if (strcmp(state, "TAKEN") == 0) channel = 0;
  else if (strcmp(state, "ASSIGNED") == 0) channel = 1;
  else if (strcmp(state, "FREE") == 0) channel = 2;
  else if (strcmp(state, "OFF") == 0) channel = -1;
  else {
    Serial.println("ERR SPOT_VAL");
    return;
  }
  setSpot(spot[0] - '0', channel);
  linkActive = true;
  lastCommandAt = millis();
  Serial.print("OK SPOT ");
  Serial.print(spot);
  Serial.print(" ");
  Serial.println(state);
}

void setup() {
  for (uint8_t spot = 0; spot < 4; spot++) {
    for (uint8_t channel = 0; channel < 3; channel++) {
      digitalWrite(LED_PINS[spot][channel], LOW);
      pinMode(LED_PINS[spot][channel], OUTPUT);
    }
  }
  Serial.begin(115200);
  Serial.println("READY LED");
}

void loop() {
  if (linkActive && millis() - lastCommandAt >= LINK_TIMEOUT_MS) {
    for (uint8_t spot = 0; spot < 4; spot++) setSpot(spot, -1);
    linkActive = false;
    Serial.println("READY LED");
  }
  while (Serial.available() > 0) {
    char ch = Serial.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      if (frameLength && !overflow) {
        frame[frameLength] = '\0';
        handleCommand(frame);
      }
      frameLength = 0;
      overflow = false;
    } else if (!overflow) {
      if (frameLength < sizeof(frame) - 1) frame[frameLength++] = ch;
      else overflow = true;
    }
  }
}
