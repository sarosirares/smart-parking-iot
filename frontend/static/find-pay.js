"use strict";

const lookup = document.querySelector("#plate-lookup");
const payment = document.querySelector("#plate-payment");
const result = document.querySelector("#find-pay-result");
const notice = document.querySelector("#find-pay-message");
const duration = document.querySelector("#payment-duration");
const grace = document.querySelector("#payment-grace");
const findPayDialog = lookup.closest("dialog");
const summaries = {
    unpaid: "Unpaid",
    paid_valid: "Paid",
    additional_due: "Additional payment due",
};
let current = null;
let pending = false;
let refreshTimer;
let displayTimer;
let retryAfter = 0;
let lookupGeneration = 0;
const REFRESH_MS = 5000;

function formatTime(seconds) {
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function setPending(value) {
    pending = value;
    lookup.querySelector("button").disabled = value;
    payment.querySelector("button").disabled = value;
}

function clearResult() {
    clearTimeout(refreshTimer);
    clearInterval(displayTimer);
    current = null;
    result.hidden = true;
    payment.hidden = true;
    payment.elements.quote.value = "";
}

async function post(form, body) {
    const response = await fetch(form.action, {
        method: "POST",
        body,
        cache: "no-store",
        signal: AbortSignal.timeout(10000),
    });
    const data = await response.json();
    if (!response.ok) {
        const error = new Error(data.error || "The request could not be completed.");
        error.status = response.status;
        if (response.status === 429) {
            const seconds = Number(response.headers.get("Retry-After"));
            retryAfter = performance.now() + (seconds > 0 ? seconds : 60) * 1000;
        }
        throw error;
    }
    return data;
}

function render(data, measuredAt) {
    current = {...data, measuredAt};
    document.querySelector("#payment-plate").textContent = data.license_plate;
    document.querySelector("#payment-summary").textContent =
        `${summaries[data.payment_state]} · Amount due: ${(data.amount_due_bani / 100).toFixed(2)} RON`;
    payment.elements.license_plate.value = data.license_plate;
    payment.elements.quote.value = data.quote || "";
    payment.hidden = !data.quote;
    result.hidden = false;
    updateTimers();
    clearInterval(displayTimer);
    displayTimer = setInterval(updateTimers, 1000);
}

function scheduleRefresh() {
    clearTimeout(refreshTimer);
    if (current) {
        refreshTimer = setTimeout(refreshSession, Math.max(REFRESH_MS, retryAfter - performance.now()));
    }
}

function refreshSession() {
    if (!current) return;
    if (pending) {
        scheduleRefresh();
        return;
    }
    const body = new FormData(lookup);
    body.set("license_plate", current.license_plate);
    body.set("session_reference", current.session_reference);
    find(body, current.session_reference);
}

async function find(body, expectedReference = null) {
    if (pending) return;
    if (performance.now() < retryAfter) {
        scheduleRefresh();
        notice.textContent = "Too many lookups. Please wait and try again.";
        return;
    }
    if (!expectedReference) clearResult();
    notice.textContent = "";
    setPending(true);
    const generation = lookupGeneration;
    try {
        const started = performance.now();
        const data = await post(lookup, body);
        if (generation !== lookupGeneration) return;
        if (expectedReference && data.session_reference !== expectedReference) {
            endSession();
            return;
        }
        render(data, (started + performance.now()) / 2);
    } catch (error) {
        if (generation !== lookupGeneration) return;
        if (expectedReference && error.status === 404) {
            endSession();
        } else {
            if (expectedReference) {
                current.quote = null;
                payment.elements.quote.value = "";
                payment.hidden = true;
            }
            notice.textContent = error.name === "TimeoutError" ? "The lookup timed out. Try again." : error.message;
        }
    } finally {
        setPending(false);
        scheduleRefresh();
    }
}

function endSession() {
    clearResult();
    notice.textContent = "The original parking session is no longer active. Look up the plate again to start a new lookup.";
}

function updateTimers() {
    if (!current) return;
    const elapsed = Math.floor((performance.now() - current.measuredAt) / 1000);
    duration.textContent = `Parked for ${formatTime(current.elapsed_seconds + elapsed)}`;
    grace.hidden = current.payment_state !== "paid_valid";
    if (grace.hidden) return;
    const remaining = Math.max(0, current.grace_seconds_remaining - elapsed);
    grace.textContent = remaining ? `Time to leave: ${formatTime(remaining)}` : "Exit window expired.";
}

lookup.addEventListener("submit", (event) => {
    event.preventDefault();
    find(new FormData(lookup));
});

payment.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (pending || !current?.quote) return;
    const body = new FormData(payment);
    notice.textContent = "";
    clearTimeout(refreshTimer);
    setPending(true);
    const generation = lookupGeneration;
    try {
        const started = performance.now();
        const data = await post(payment, body);
        if (generation !== lookupGeneration) return;
        render(data, (started + performance.now()) / 2);
        notice.textContent = "Simulated payment recorded.";
    } catch (error) {
        if (generation !== lookupGeneration) return;
        clearResult();
        notice.textContent = error.name === "TimeoutError"
            ? "Payment could not be confirmed. Look up the plate before trying again."
            : error.message;
    } finally {
        setPending(false);
        scheduleRefresh();
    }
});

window.addEventListener("focus", updateTimers);

findPayDialog?.addEventListener("close", () => {
    lookupGeneration += 1;
    clearResult();
    lookup.reset();
    notice.textContent = "";
});
