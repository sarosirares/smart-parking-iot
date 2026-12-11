"use strict";

const map = document.querySelector(".parking-map");
const bays = Array.from(map.querySelectorAll("[data-spot]"));
const counter = document.querySelector("#availability");
const message = document.querySelector("#map-message");
const labels = new Map([
    ["available", "Available"],
    ["reserved", "Reserved"],
    ["occupied", "Occupied"],
    ["unknown", "Unknown"],
]);
let selectedSpot = null;

function showMessage(text) {
    if (message.textContent !== text) message.textContent = text;
}

function selectBay(bay) {
    if (bay.dataset.status !== "available") return;
    selectedSpot = selectedSpot === bay.dataset.spot ? null : bay.dataset.spot;
    for (const candidate of bays) {
        candidate.setAttribute("aria-pressed", String(candidate.dataset.spot === selectedSpot));
    }
    showMessage(selectedSpot ? `${selectedSpot} selected` : "");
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
    if (!online) {
        showMessage("Live parking status is unavailable.");
    } else if (selectionLost) {
        showMessage("The selected spot is no longer available.");
    } else if (message.textContent === "Live parking status is unavailable.") {
        showMessage("");
    }
}

async function refreshSpots() {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
        const response = await fetch(map.dataset.spotsUrl, {
            cache: "no-store",
            signal: controller.signal,
        });
        if (!response.ok) throw new Error("Parking API unavailable");
        const {spots} = await response.json();
        if (!Array.isArray(spots)) throw new Error("Invalid parking response");
        renderSpots(spots, true);
    } catch {
        renderSpots([], false);
    } finally {
        clearTimeout(timeout);
        setTimeout(refreshSpots, 5000);
    }
}

refreshSpots();
