"use strict";

const map = document.querySelector(".parking-map");
const bays = Array.from(map.querySelectorAll("[data-spot]"));
const counter = document.querySelector("#availability");
const message = document.querySelector("#map-message");
const reservationPanel = document.querySelector("#reservation-panel");
const reservationForm = document.querySelector("#reservation-form");
const spotDialog = document.querySelector("#spot-dialog");
const spotDetail = document.querySelector("#spot-detail");
const spotFeedback = document.querySelector("#spot-feedback");
const accountFeedback = document.querySelectorAll(".account-feedback");
const vehicleForm = document.querySelector("#vehicle-add");
const signIn = document.querySelector("#reservation-sign-in");
const activeList = document.querySelector("#active-reservations");
const historyList = document.querySelector("#reservation-history");
const activeSessions = document.querySelector("#active-parking-sessions");
const completedSessions = document.querySelector("#completed-parking-sessions");
const labels = new Map([
    ["available", "Available"],
    ["reserved", "Reserved"],
    ["occupied", "Occupied"],
    ["unknown", "Unknown"],
]);
let selectedSpot = null;
let online = false;
let vehicleDetailsSnapshot = "";
let mutationPending = false;
let sessionExpired = false;
let mapRequest = 0;
let reservationRequest = 0;
let serverClock = null;
let reservationSnapshot = "";
let vehicleSnapshot = "";

function showMessage(text) {
    if (message.textContent !== text) message.textContent = text;
}

function selectBay(bay) {
    if (mutationPending) return;
    selectedSpot = bay.dataset.spot;
    spotFeedback.textContent = "";
    reservationForm?.reset();
    if (reservationForm) {
        reservationForm.elements.vehicle_mode.value =
            reservationForm.elements.vehicle_id.options.length > 1 ? "saved" : "manual";
        syncVehicleMode();
    }
    syncSelection();
    spotDialog.showModal();
}

function syncSelection() {
    const bay = bays.find(candidate => candidate.dataset.spot === selectedSpot);
    const available = online && bay?.dataset.status === "available";
    if (bay) {
        document.querySelector("#spot-title").textContent = selectedSpot;
        spotDetail.textContent = online ? labels.get(bay.dataset.status) : "Parking status unavailable.";
    }
    if (reservationForm) {
        reservationForm.hidden = !available || sessionExpired || mutationPending;
        reservationForm.elements.spot_number.value = selectedSpot || "";
    }
    if (signIn) signIn.hidden = !available || Boolean(reservationForm && !sessionExpired);
}

for (const button of document.querySelectorAll("[data-dialog]")) {
    button.addEventListener("click", () => document.getElementById(button.dataset.dialog).showModal());
}

for (const bay of bays) {
    bay.addEventListener("click", () => selectBay(bay));
    bay.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            if (!event.repeat) selectBay(bay);
        }
    });
}

function renderSpots(spots, connected) {
    online = connected;
    const readings = new Map(spots.map(spot => [spot.spot_number, spot]));
    let available = 0;
    let known = 0;
    for (const bay of bays) {
        const spot = bay.dataset.spot;
        const reading = readings.get(spot);
        const status = reading?.status;
        if (!online) {
            bay.setAttribute("aria-label", `${spot}, status unavailable`);
            continue;
        }
        const label = labels.get(status) || "Unknown";
        if (typeof reading?.is_occupied === "boolean") known += 1;
        bay.dataset.status = labels.has(status) ? status : "unknown";
        if (status === "available") available += 1;
        bay.setAttribute("aria-label", `${spot}, ${label.toLowerCase()}`);
        bay.querySelector(".spot-status").textContent = label;
        bay.querySelector(".spot-symbol").textContent = label === "Unknown" ? "—" : "P";
    }

    map.classList.toggle("disconnected", !online);
    const availability = `${online ? available : "—"} / ${bays.length} available`;
    if (counter.textContent !== availability) counter.textContent = availability;
    if (!online) showMessage("Disconnected");
    else if (known === bays.length) showMessage("Sensors online");
    else if (known) showMessage("Limited availability");
    else showMessage("Hardware unavailable");
    syncSelection();
}

async function requestJson(url, options = {}, timeoutMs = 5000) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
        const response = await fetch(url, {cache: "no-store", ...options, signal: controller.signal});
        const data = response.headers.get("content-type")?.includes("application/json")
            ? await response.json() : null;
        return {response, data};
    } finally {
        clearTimeout(timeout);
    }
}

async function refreshSpots() {
    if (mutationPending) return;
    const request = ++mapRequest;
    try {
        const {response, data} = await requestJson(map.dataset.spotsUrl);
        if (!response.ok || !Array.isArray(data?.spots)) throw new Error("Invalid parking response");
        if (request === mapRequest) renderSpots(data.spots, true);
    } catch {
        if (request === mapRequest) renderSpots([], false);
    }
}

function showExpiredSession() {
    sessionExpired = true;
    for (const section of document.querySelectorAll(".account-content")) section.hidden = true;
    for (const list of document.querySelectorAll("#active-vehicles, #archived-vehicles")) list.replaceChildren();
    activeList.replaceChildren();
    historyList.replaceChildren();
    activeSessions.replaceChildren();
    completedSessions.replaceChildren();
    reservationForm.reset();
    reservationForm.elements.vehicle_id.replaceChildren();
    for (const feedback of [...accountFeedback, spotFeedback]) {
        const link = document.createElement("a");
        link.href = signIn.querySelector("a").href;
        link.textContent = "Log in again";
        feedback.replaceChildren("Your session has ended. ", link);
    }
    syncSelection();
}

function updateVehicles(vehicles) {
    const snapshot = JSON.stringify(vehicles);
    if (snapshot === vehicleSnapshot) return;
    vehicleSnapshot = snapshot;
    const select = reservationForm.elements.vehicle_id;
    const selected = select.value;
    select.replaceChildren(new Option("Select a vehicle", ""));
    for (const vehicle of vehicles) {
        select.add(new Option(vehicle.license_plate, vehicle.id));
    }
    if (vehicles.some(vehicle => String(vehicle.id) === selected)) select.value = selected;
    syncVehicleMode();
}

function syncVehicleMode() {
    const {vehicle_mode: mode, vehicle_id: saved, license_plate: manual} = reservationForm.elements;
    const hasSaved = saved.options.length > 1;
    mode[0].disabled = !hasSaved;
    if (!hasSaved || !mode.value) mode.value = "manual";
    for (const [field, enabled] of [[saved, mode.value === "saved"], [manual, mode.value === "manual"]]) {
        field.closest("label").hidden = !enabled;
        field.disabled = !enabled;
        field.required = enabled;
        if (!enabled) field.value = "";
    }
}

function renderVehicles(data) {
    const snapshot = JSON.stringify([
        data.vehicles, data.archived_vehicles, data.reservations,
        data.parking_sessions.map(({license_plate, entry_time, exit_time}) => [license_plate, entry_time, exit_time]),
    ]);
    if (snapshot === vehicleDetailsSnapshot) return;
    vehicleDetailsSnapshot = snapshot;
    for (const [selector, vehicles, archived] of [
        ["#active-vehicles", data.vehicles, false],
        ["#archived-vehicles", data.archived_vehicles, true],
    ]) {
        const list = document.querySelector(selector);
        list.replaceChildren();
        if (!vehicles.length) {
            const item = document.createElement("li");
            item.textContent = archived ? "No archived vehicles." : "No active vehicles.";
            list.append(item);
        }
        for (const vehicle of vehicles) {
            const sessions = data.parking_sessions.filter(session => session.license_plate === vehicle.license_plate);
            const reservations = data.reservations.filter(reservation => reservation.license_plate === vehicle.license_plate);
            const item = document.createElement("li");
            const status = archived ? "Archived" : sessions.some(session => session.exit_time === null) ? "Parking"
                : reservations.some(reservation => reservation.status === "active") ? "Reserved" : "No current allocation";
            const plate = document.createElement("strong");
            plate.className = "record-plate";
            plate.textContent = vehicle.license_plate;
            item.append(plate, status);
            if (!archived) {
                const button = document.createElement("button");
                button.type = "button";
                button.dataset.archiveVehicle = vehicle.id;
                button.textContent = "Archive";
                button.setAttribute("aria-label", `Archive ${vehicle.license_plate}`);
                item.append(button);
            }
            const details = document.createElement("details");
            const title = document.createElement("summary");
            title.textContent = "Parking history";
            const history = document.createElement("ul");
            for (const session of sessions) {
                const visit = document.createElement("li");
                const entry = new Date(session.entry_time * 1000).toLocaleString("en-GB");
                visit.textContent = `${session.spot_number} — Entered ${entry}`;
                if (session.exit_time !== null) {
                    const exit = new Date(session.exit_time * 1000).toLocaleString("en-GB");
                    visit.append(document.createElement("br"), `Exited ${exit}`);
                }
                history.append(visit);
            }
            if (!sessions.length) {
                const visit = document.createElement("li");
                visit.textContent = "No parking sessions.";
                history.append(visit);
            }
            details.append(title, history);
            item.append(details);
            list.append(item);
        }
    }
}

function renderReservations(reservations) {
    const snapshot = JSON.stringify(reservations);
    if (snapshot === reservationSnapshot) return;
    reservationSnapshot = snapshot;
    activeList.replaceChildren();
    historyList.replaceChildren();
    for (const reservation of reservations) {
        const item = document.createElement("li");
        const plate = document.createElement("strong");
        plate.className = "record-plate";
        plate.textContent = reservation.license_plate;
        item.append(plate, reservation.spot_number);
        if (reservation.status === "active") {
            const countdown = document.createElement("time");
            countdown.dataset.expires = reservation.expires_at;
            countdown.dateTime = new Date(reservation.expires_at * 1000).toISOString();
            const cancel = document.createElement("button");
            cancel.type = "button";
            cancel.textContent = "Cancel";
            cancel.dataset.reservationId = reservation.id;
            cancel.setAttribute("aria-label", `Cancel reservation for ${reservation.spot_number}`);
            item.append(countdown, cancel);
            activeList.append(item);
        } else {
            const status = reservation.status[0].toUpperCase() + reservation.status.slice(1);
            const created = new Date(reservation.created_at * 1000).toLocaleString("en-GB");
            item.append(` — ${status}`, document.createElement("br"), created);
            historyList.append(item);
        }
    }
    for (const [list, emptyMessage] of [[activeList, "No active reservations."], [historyList, "No past reservations."]]) {
        if (list.childElementCount === 0) {
            const item = document.createElement("li");
            item.textContent = emptyMessage;
            list.append(item);
        }
    }
}

function formatDuration(seconds) {
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function renderParkingSessions(sessions, now) {
    const focusedSession = document.activeElement?.dataset.paySession;
    activeSessions.replaceChildren();
    completedSessions.replaceChildren();
    for (const session of sessions) {
        const item = document.createElement("li");
        const entry = new Date(session.entry_time * 1000).toLocaleString("en-GB");
        const plate = document.createElement("strong");
        plate.className = "record-plate";
        plate.textContent = session.license_plate;
        item.append(plate, `${session.spot_number} — Entered ${entry}`);
        const details = document.createElement("span");
        details.className = "parking-session-details";
        const price = document.createElement("strong");
        price.className = "record-price";
        item.append(details, price);
        if (session.payment_state === "completed") {
            const exit = new Date(session.exit_time * 1000).toLocaleString("en-GB");
            details.textContent = `Exited ${exit}\nParked for ${formatDuration(session.elapsed_seconds)}`;
            price.textContent = `Total paid: ${(session.total_paid_bani / 100).toFixed(2)} RON`;
            completedSessions.append(item);
            continue;
        }
        const status = {
            unpaid: "Unpaid", paid_valid: "Paid", additional_due: "Additional payment due",
        }[session.payment_state];
        details.textContent = status;
        price.textContent = `Amount due: ${(session.amount_due_bani / 100).toFixed(2)} RON`;
        const timers = document.createElement("span");
        timers.className = "parking-session-details";
        timers.dataset.entry = session.entry_time;
        if (session.payment_state === "paid_valid") {
            timers.dataset.exitDeadline = now + session.grace_seconds_remaining;
        }
        item.append(timers);
        if (session.quote) {
            const button = document.createElement("button");
            button.type = "button";
            button.className = "primary";
            button.textContent = "Simulate payment";
            button.dataset.paySession = session.id;
            button.dataset.quote = session.quote;
            button.setAttribute("aria-label", `Simulate payment for ${session.license_plate}`);
            item.append(button);
        }
        activeSessions.append(item);
    }
    for (const [list, emptyMessage] of [[activeSessions, "No active parking sessions."],
                                       [completedSessions, "No completed parking sessions."]]) {
        if (list.childElementCount === 0) {
            const item = document.createElement("li");
            item.textContent = emptyMessage;
            list.append(item);
        }
    }
    if (focusedSession) {
        activeSessions.querySelector(`[data-pay-session="${focusedSession}"]`)?.focus({preventScroll: true});
    }
}

function updateCountdowns() {
    if (!serverClock || sessionExpired) return;
    const now = serverClock.seconds + (performance.now() - serverClock.measuredAt) / 1000;
    let deadlineReached = false;
    for (const countdown of activeList.querySelectorAll("[data-expires]")) {
        const remaining = Math.max(0, Math.ceil(Number(countdown.dataset.expires) - now));
        const minutes = Math.floor(remaining / 60);
        const seconds = String(remaining % 60).padStart(2, "0");
        countdown.textContent = remaining ? `Expires in ${minutes}:${seconds}` : "Expired";
        countdown.nextElementSibling.disabled = mutationPending || remaining === 0;
        if (remaining === 0 && !countdown.dataset.checked && !mutationPending) {
            countdown.dataset.checked = "true";
            deadlineReached = true;
        }
    }
    for (const timer of activeSessions.querySelectorAll("[data-entry]")) {
        const elapsed = Math.max(0, Math.floor(now - Number(timer.dataset.entry)));
        timer.textContent = `Parked for ${formatDuration(elapsed)}`;
        if (timer.dataset.exitDeadline) {
            const remaining = Math.max(0, Math.ceil(Number(timer.dataset.exitDeadline) - now));
            timer.textContent += remaining ? `\nTime to leave: ${formatDuration(remaining)}` : "\nExit window expired";
            if (!remaining && !timer.dataset.checked && !mutationPending) {
                timer.dataset.checked = "true";
                deadlineReached = true;
            }
        }
    }
    for (const pay of activeSessions.querySelectorAll("[data-pay-session]")) pay.disabled = mutationPending;
    if (deadlineReached) {
        refreshReservations();
        refreshSpots();
    }
}

async function refreshReservations() {
    if (!reservationPanel || sessionExpired || mutationPending) return;
    const request = ++reservationRequest;
    const started = performance.now();
    try {
        const {response, data} = await requestJson(reservationPanel.dataset.url);
        if (request !== reservationRequest) return;
        if (response.status === 401) {
            showExpiredSession();
            return;
        }
        if (!response.ok || !Number.isInteger(data?.server_now)) throw new Error("Invalid reservation response");
        serverClock = {seconds: data.server_now, measuredAt: (started + performance.now()) / 2};
        updateVehicles(data.vehicles);
        renderVehicles(data);
        renderReservations(data.reservations);
        renderParkingSessions(data.parking_sessions, data.server_now);
        updateCountdowns();
        for (const feedback of accountFeedback) {
            if (feedback.textContent === "Could not refresh your account.") feedback.textContent = "";
        }
    } catch {
        if (request === reservationRequest) {
            for (const feedback of accountFeedback) feedback.textContent = "Could not refresh your account.";
        }
    }
}

async function submitMutation(url, body, action, feedback) {
    if (mutationPending || sessionExpired) return;
    mutationPending = true;
    // Ignore any read started before this write. A fresh read follows the response.
    mapRequest += 1;
    reservationRequest += 1;
    reservationForm.querySelector("fieldset").disabled = true;
    const vehicleButtons = vehicleForm.closest("dialog").querySelectorAll('button:not(.quiet)');
    for (const button of vehicleButtons) button.disabled = true;
    updateCountdowns();
    try {
        const {response, data} = await requestJson(url, {method: "POST", body, headers: {Accept: "application/json"}}, 10000);
        if (response.status === 401) {
            showExpiredSession();
        } else if (!response.ok) {
            feedback.textContent = data?.error || "Could not update your parking.";
        } else {
            feedback.textContent = {
                reserve: "Spot reserved.", cancel: "Reservation cancelled.", pay: "Simulated payment recorded.",
                add: "Vehicle saved.", archive: "Vehicle archived.",
            }[action];
            if (action === "reserve") {
                reservationForm.reset();
                reservationForm.hidden = true;
                online = false; // Wait for a fresh map after changing this spot.
            } else if (action === "add") {
                vehicleForm.reset();
            }
        }
    } catch {
        feedback.textContent = "Could not confirm the update. Check My Parking before retrying.";
    } finally {
        mutationPending = false;
        reservationForm.querySelector("fieldset").disabled = false;
        for (const button of vehicleButtons) button.disabled = false;
        refreshSpots();
        refreshReservations();
    }
}

if (reservationForm) {
    for (const mode of reservationForm.elements.vehicle_mode) {
        mode.addEventListener("change", syncVehicleMode);
    }
    reservationForm.addEventListener("submit", (event) => {
        event.preventDefault();
        if (!reservationForm.hidden && online) submitMutation(reservationForm.action, new FormData(reservationForm), "reserve", spotFeedback);
    });
    activeList.addEventListener("click", (event) => {
        const id = event.target.dataset.reservationId;
        if (!id) return;
        const body = new FormData();
        body.set("csrf_token", reservationForm.elements.csrf_token.value);
        submitMutation(`${reservationPanel.dataset.url}/${id}/cancel`, body, "cancel", activeList.closest("dialog").querySelector(".account-feedback"));
    });
    activeSessions.addEventListener("click", (event) => {
        const {paySession, quote} = event.target.dataset;
        if (!paySession) return;
        const body = new FormData();
        body.set("csrf_token", reservationForm.elements.csrf_token.value);
        body.set("quote", quote);
        const url = reservationPanel.dataset.payUrl.replace("/0/pay", `/${paySession}/pay`);
        submitMutation(url, body, "pay", activeSessions.closest("dialog").querySelector(".account-feedback"));
    });
    const vehicleFeedback = vehicleForm.closest("dialog").querySelector(".account-feedback");
    vehicleForm.addEventListener("submit", (event) => {
        event.preventDefault();
        submitMutation(vehicleForm.action, new FormData(vehicleForm), "add", vehicleFeedback);
    });
    document.querySelector("#active-vehicles").addEventListener("click", (event) => {
        const id = event.target.dataset.archiveVehicle;
        if (!id) return;
        const body = new FormData();
        body.set("csrf_token", vehicleForm.elements.csrf_token.value);
        const url = reservationPanel.dataset.archiveUrl.replace("/0/archive", `/${id}/archive`);
        submitMutation(url, body, "archive", vehicleFeedback);
    });
    refreshReservations();
    setInterval(refreshReservations, 10000);
    setInterval(updateCountdowns, 1000);
}

window.addEventListener("focus", () => {
    refreshSpots();
    refreshReservations();
});
refreshSpots();
setInterval(refreshSpots, 5000);
