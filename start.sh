#!/usr/bin/env bash
set +x
set -e

case ${BASH_SOURCE[0]} in
    */*) cd -- "${BASH_SOURCE[0]%/*}" ;;
esac
config_dir="$HOME/.config/smart-parking"
secret_file="$config_dir/secret-key"
if [[ ! -r "$secret_file" ]] || [[ -z $(<"$secret_file") ]]; then
    echo "The Flask secret key file is missing, unreadable, or empty." >&2
    exit 1
fi

exec 9>"$config_dir/launcher.lock"
if ! flock -n 9; then
    echo "Smart Parking is already running or its launcher lock is unavailable." >&2
    exit 1
fi

source "$HOME/lpr-venv/bin/activate"
export SMART_PARKING_SERIAL_PORT="${SMART_PARKING_SERIAL_PORT:-/dev/serial/by-path/platform-fd500000.pcie-pci-0000:01:00.0-usb-0:1.1:1.0-port0}"
export SMART_PARKING_LED_PORT="${SMART_PARKING_LED_PORT:-/dev/serial/by-path/platform-fd500000.pcie-pci-0000:01:00.0-usb-0:1.2:1.0-port0}"
export SMART_PARKING_SENSOR_MAX_AGE_SECONDS=8 SMART_PARKING_SUPERVISED=1

if { exec 8<>/dev/tcp/127.0.0.1/5000; } 2>/dev/null; then
    exec 8>&-
    echo "Port 5000 is already in use." >&2
    exit 1
fi

flask_pid=
cleanup() {
    if [[ -n "$flask_pid" ]]; then
        kill "$flask_pid" 2>/dev/null || true
        wait "$flask_pid" 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

SMART_PARKING_SECRET_KEY="$(<"$secret_file")" \
    python -m flask --app backend.app:create_app run --host 0.0.0.0 --port 5000 --no-reload --no-debugger &
flask_pid=$!

for ((attempt = 0; attempt < 50; attempt++)); do
    kill -0 "$flask_pid" 2>/dev/null || break
    if { exec 8<>/dev/tcp/127.0.0.1/5000; } 2>/dev/null; then
        status=
        if printf 'GET /api/health HTTP/1.0\r\n\r\n' >&8; then
            IFS= read -r -t 0.2 status <&8 || true
        fi
        exec 8>&-
        if [[ "$status" == HTTP/*" 200 "* ]] && kill -0 "$flask_pid" 2>/dev/null; then
            python -m hardware.sync_sensors
            exit
        fi
    fi
    sleep 0.1
done

echo "Flask did not become healthy on port 5000. The hardware worker was not started." >&2
exit 1
