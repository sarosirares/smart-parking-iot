"use strict";

const map = document.querySelector(".parking-map");
const bays = Array.from(map.querySelectorAll("[data-spot]"));
const counter = document.querySelector("#availability");
const message = document.querySelector("#map-message");
const reservationPanel = document.querySelector("#reservation-panel");
const reservationForm = document.querySelector("#reservation-form");
const signIn = document.querySelector("#reservation-sign-in");
const reservationMessage = document.querySelector("#reservation-message");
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
    if (mutationPending || bay.dataset.status !== "available") return;
    selectedSpot = selectedSpot === bay.dataset.spot ? null : bay.dataset.spot;
    syncSelection();
    showMessage(selectedSpot ? `${selectedSpot} selected` : "");
}

function syncSelection() {
    for (const candidate of bays) {
        candidate.setAttribute("aria-pressed", String(candidate.dataset.spot === selectedSpot));
    }
    if (reservationForm) {
        reservationForm.hidden = !selectedSpot || sessionExpired;
        reservationForm.elements.spot_number.value = selectedSpot || "";
        document.querySelector("#reservation-spot").textContent = selectedSpot || "";
    } else if (signIn) {
        signIn.hidden = !selectedSpot;
    }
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

function renderSpots(spots, online) {
    const statuses = new Map(spots.map(({spot_number, status}) => [spot_number, status]));
    let available = 0;
    let selectionLost = false;

    for (const bay of bays) {
        const spot = bay.dataset.spot;
        const reported = statuses.get(spot);
        const status = labels.has(reported) ? reported : "unknown";
        const selectable = status === "available";
        if (selectable) available += 1;
        if (!selectable && selectedSpot === spot) {
            selectedSpot = null;
            selectionLost = true;
        }
        bay.dataset.status = status;
        bay.setAttribute("tabindex", selectable ? "0" : "-1");
        bay.setAttribute("aria-disabled", String(!selectable));
        bay.setAttribute("aria-pressed", String(selectedSpot === spot));
        bay.setAttribute("aria-label", `${spot}, ${labels.get(status).toLowerCase()}`);
        bay.querySelector(".spot-status").textContent = labels.get(status);
        bay.querySelector(".spot-symbol").textContent = status === "unknown" ? "—" : "P";
    }

    const availability = `${online ? available : "—"} / ${bays.length} available`;
    if (counter.textContent !== availability) counter.textContent = availability;
    syncSelection();
    if (!online) {
        showMessage("Live parking status is unavailable.");
    } else if (selectionLost) {
        showMessage("The selected spot is no longer available.");
    } else if (message.textContent === "Live parking status is unavailable.") {
        showMessage("");
    }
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
    document.querySelector("#reservation-lists").hidden = true;
    activeList.replaceChildren();
    historyList.replaceChildren();
    activeSessions.replaceChildren();
    completedSessions.replaceChildren();
    reservationForm.reset();
    reservationForm.elements.vehicle_id.replaceChildren();
    signIn.hidden = false;
    reservationMessage.textContent = "Your session has ended. Sign in to manage your parking.";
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
}

function renderReservations(reservations) {
    const snapshot = JSON.stringify(reservations);
    if (snapshot === reservationSnapshot) return;
    reservationSnapshot = snapshot;
    activeList.replaceChildren();
    historyList.replaceChildren();
    for (const reservation of reservations) {
        const item = document.createElement("li");
        item.textContent = `${reservation.spot_number} · ${reservation.license_plate} · `;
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
            item.append(`${status} · ${created}`);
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
        item.textContent = `${session.license_plate} · ${session.spot_number} · Entered ${entry}`;
        const details = document.createElement("span");
        details.className = "parking-session-details";
        item.append(details);
        if (session.payment_state === "completed") {
            const exit = new Date(session.exit_time * 1000).toLocaleString("en-GB");
            details.textContent = `Exited ${exit} · Parked for ${formatDuration(session.elapsed_seconds)}`
                + ` · Total paid: ${(session.total_paid_bani / 100).toFixed(2)} RON`;
            completedSessions.append(item);
            continue;
        }
        const status = {
            unpaid: "Unpaid", paid_valid: "Paid", additional_due: "Additional payment due",
        }[session.payment_state];
        details.textContent = `${status} · Amount due: ${(session.amount_due_bani / 100).toFixed(2)} RON`;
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
            timer.textContent += remaining ? ` · Time to leave: ${formatDuration(remaining)}` : " · Exit window expired";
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
        renderReservations(data.reservations);
        renderParkingSessions(data.parking_sessions, data.server_now);
        updateCountdowns();
        if (reservationMessage.textContent === "Could not refresh reservations.") reservationMessage.textContent = "";
    } catch {
        if (request === reservationRequest) reservationMessage.textContent = "Could not refresh reservations.";
    }
}

async function submitMutation(url, body, action) {
    if (mutationPending || sessionExpired) return;
    mutationPending = true;
    // Ignore any read started before this write. A fresh read follows the response.
    mapRequest += 1;
    reservationRequest += 1;
    reservationForm.querySelector("fieldset").disabled = true;
    updateCountdowns();
    try {
        const {response, data} = await requestJson(url, {method: "POST", body}, 10000);
        if (response.status === 401) {
            showExpiredSession();
        } else if (!response.ok) {
            reservationMessage.textContent = data?.error || "Could not update your parking.";
        } else {
            reservationMessage.textContent = {
                reserve: "Spot reserved.", cancel: "Reservation cancelled.", pay: "Simulated payment recorded.",
            }[action];
            if (action === "reserve") {
                selectedSpot = null;
                reservationForm.reset();
                syncSelection();
                showMessage("");
            }
        }
    } catch {
        reservationMessage.textContent = "Could not confirm the update. Check My Parking before retrying.";
    } finally {
        mutationPending = false;
        reservationForm.querySelector("fieldset").disabled = false;
        refreshSpots();
        refreshReservations();
    }
}

if (reservationForm) {
    const {vehicle_id: vehicleSelect, license_plate: plateInput} = reservationForm.elements;
    vehicleSelect.addEventListener("change", () => { if (vehicleSelect.value) plateInput.value = ""; });
    plateInput.addEventListener("input", () => { if (plateInput.value.trim()) vehicleSelect.value = ""; });
    reservationForm.addEventListener("submit", (event) => {
        event.preventDefault();
        if (selectedSpot) submitMutation(reservationForm.action, new FormData(reservationForm), "reserve");
    });
    activeList.addEventListener("click", (event) => {
        const id = event.target.dataset.reservationId;
        if (!id) return;
        const body = new FormData();
        body.set("csrf_token", reservationForm.elements.csrf_token.value);
        submitMutation(`${reservationPanel.dataset.url}/${id}/cancel`, body, "cancel");
    });
    activeSessions.addEventListener("click", (event) => {
        const {paySession, quote} = event.target.dataset;
        if (!paySession) return;
        const body = new FormData();
        body.set("csrf_token", reservationForm.elements.csrf_token.value);
        body.set("quote", quote);
        const url = reservationPanel.dataset.payUrl.replace("/0/pay", `/${paySession}/pay`);
        submitMutation(url, body, "pay");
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
