# Smart Parking

Smart Parking is a four-space IoT parking prototype. The Flask application serves the parking map over the local network and uses SQLite for accounts, vehicles, reservations, sessions, and simulated payments. Drivers can reserve a space with an account or enter as guests when a confirmed free space is available. Account holders manage their sessions in My Parking. Guests can use Find & Pay.

## Hardware

| Component | Role |
| --- | --- |
| Raspberry Pi and camera | Host the web app and hardware worker. A single camera reads plates presented for either lane. |
| Arduino Mega | Reads four parking sensors and two lane sensors, drives both barrier servos, and updates the entrance LCD. |
| Arduino Uno | Drives three LEDs per space over a separate USB serial connection. Green means available, yellow means reserved, red means occupied, and off means unknown. |

The web map, LEDs, and LCD use the same backend parking statuses. Physical sensor occupancy and logical allocation are tracked separately.

## Run on the Raspberry Pi

From the repository root, activate the project virtual environment and install the web and serial dependencies.

```bash
python -m pip install -r requirements.txt -r hardware/requirements.txt
```

The supervised hardware workflow also requires Picamera2 and FastALPR in the worker's Python environment. Flash the Mega sketch in `hardware/megaservoandled/` and the Uno sketch in `hardware/uno_parking_leds/`.

Initialize the local database on a fresh setup with `python -m backend.database`. For an existing installation, use its existing database. Set `SMART_PARKING_SECRET_KEY` from your persistent local configuration before starting Flask. Set the same sensor freshness limit in both the Flask and worker environments.

```bash
export SMART_PARKING_SENSOR_MAX_AGE_SECONDS=8
python -m flask --app backend.app:create_app run --host 0.0.0.0
```

In the worker terminal, use the actual paths for the two boards. Both port settings are required. Stable USB device links are preferable when available.

```bash
export SMART_PARKING_SENSOR_MAX_AGE_SECONDS=8
export SMART_PARKING_SERIAL_PORT='/dev/serial/by-id/<Mega>'
export SMART_PARKING_LED_PORT='/dev/serial/by-id/<Uno>'
export SMART_PARKING_SUPERVISED=1
python -m hardware.sync_sensors
```

Enable supervised barrier operation only with both barrier arms disconnected until physical clearance can be verified. The worker starts disarmed. With both lanes confirmed clear, enter `rearm`. Use `status` to inspect lane state, `rearm` after a communication fault, or `rearm entry` / `rearm exit` for a critical fault isolated to one lane. Use `quit` to stop. Automatic confirmation infers passage from sustained valid clearance in this prototype.

A disconnected Uno is retried independently and receives the latest LED states when it reconnects. The Uno turns its LEDs off after five seconds without a valid command.

## Admin Dashboard

Administrators can sign in and open `/admin` (linked from the top bar for `admin` accounts) to monitor and control all parking operations: live spot status and manual sensor overrides, users and roles, vehicles, reservations, entry/exit authorizations, active/guest sessions, simulated payments/waivers, manual session reconciliation, and live Raspberry Pi hardware worker controls (telemetry, lane rearm, barrier commands, plate submission, passage confirmation, and 16×2 LCD messages).

Upgrade an existing database to add the hardware bridge tables with `python -m backend.database`.

Create or promote an administrator account via the CLI:

```bash
python -m backend.admin create --username admin --email admin@example.com
python -m backend.admin promote user@example.com
python -m backend.admin list
```

Alternatively, set `SMART_PARKING_BOOTSTRAP_ADMIN=admin@example.com` (and optionally `SMART_PARKING_BOOTSTRAP_ADMIN_PASSWORD` and `SMART_PARKING_BOOTSTRAP_ADMIN_USERNAME`) in the Flask environment to automatically promote or create an admin account on startup.

## Optional camera diagnostic

With the hardware worker stopped so the camera is free, run `python -m uvicorn camera.stream:app` in an environment with Picamera2, FastALPR, OpenCV, FastAPI, and Uvicorn. The diagnostic serves `/video` and `/status`.

## Verification

Run the regression suite with `python -m unittest discover -s tests`. For the physical demonstration, verify reservation-to-exit and guest flows, full capacity, expired reservations, unrecognized plates, ambiguous lane detections, and USB disconnect and recovery.
