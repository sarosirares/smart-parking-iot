# Smart Parking - IoT Parking Management System

## Project Overview

The system monitors four/five parking spaces using ultrasonic sensors and shows their availability on a web-based parking map. Each space also has an LED indicator to display whether it is **available**, **reserved**, or **occupied**.

A camera connected to a Raspberry Pi reads printed license plates. The server uses the recognized plate number, current availability, reservations, and parking session data to decide whether to authorize entry or exit.

Users can register an account, add vehicles, reserve a specific space, and view their active parking session. **Payments will be simulated in the web application and completed before the driver approaches the exit barrier.**

## Hardware

| Component | Quantity | Purpose |
| --- | ---: | --- |
| Raspberry Pi | 1 | Python web server, image processing, parking logic, and local database |
| Raspberry Pi-compatible camera | 1 | Capture images for license plate recognition |
| Arduino | 1 | Read sensors and control indicators and barriers |
| Ultrasonic sensors | 5 | Detect whether individual parking spaces are occupied |
| Servo motors | 2 | Raise and lower the entrance and exit barriers |
| LEDs | 4/5 | Indicate available, reserved, and occupied spaces |
| LCD display | 1 | Show the number of available spaces at the entrance |
| Cars (Toys) | 4 | Demonstrate parking and license plate recognition |
| Thin wooden board | 1 | Base for the physical parking layout |

## Proposed Architecture

```text
          Phone / Laptop (Web Browser)
                     |
                Wi-Fi / HTTP
                     |
                Raspberry Pi
          +-----------------------+
          | Python + Flask        |
          | SQLite database       |
          | OpenCV + ...          |
          | Camera processing     |
          +-----------------------+
                     |
                  USB Serial
                     |
                   Arduino
          +-----------------------+
          | 4/5 ultrasonic sensors|
          | Parking space LEDs    |
          | LCD display           |
          | 2 barrier servos      |
          +-----------------------+
```

## Proposed Software Stack

| Layer | Technology |
| --- | --- |
| Backend and API | Python, Flask |
| Frontend | HTML, CSS, JavaScript |
| Database | local or cloud |
| Image processing | OpenCV |
| License plate text recognition | ... |
| Networking | Wi-Fi, HTTP/TCP-IP |


## Planned Features

### Web Application

- User registration and login. (?)
- A **2D parking map** matching the physical layout of the five spaces.
- Live status indicators: **available / reserved / occupied**.
- Selection and reservation of a particular available space.
- Automatic reservation expiration if the vehicle does not arrive within a configured period (**15 minutes proposed**).
- Active parking sessions with entry time, elapsed duration, and amount due.
- **Simulated payments before departure**, with a grace period after payment.
- An administrator interface for viewing events, handling errors, and manually controlling barriers during the demonstration.

### Physical Prototype

- Four/Five ultrasonic sensors monitoring parking occupancy.
- LED indicators for each parking space.
- An LCD showing the number of spaces available for new arrivals.
- Two servo-operated barriers, one at the entrance and one at the exit.
- Camera-based recognition of printed license plates on 3D-printed model cars.
- A compact parking layout built on a thin wooden board.

## Main User Scenarios

**Reservation and entry:** A user logs in, selects a registered vehicle and an available space, and confirms a reservation. Upon arrival, the camera reads the license plate. The server checks the reservation and authorizes entry when appropriate.

**Entry without a reservation:** If capacity is available, the system may create a parking session for the recognized vehicle. The exact walk-in access workflow remains to be finalized.

**Parking space occupancy:** A sensor detects a model car, the hardware controller reports the change to the Raspberry Pi, and the web application and LED indicators update accordingly.

**Payment and exit:** The user opens their active session in the web application and completes a simulated payment **before driving to the exit**. When the car reaches the barrier, the camera reads the license plate, the server verifies payment status, and the barrier opens if departure is authorized.