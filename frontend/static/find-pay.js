"use strict";

const lookup = document.querySelector("#plate-lookup");
const payment = document.querySelector("#plate-payment");
const result = document.querySelector("#find-pay-result");
const notice = document.querySelector("#find-pay-message");
const duration = document.querySelector("#payment-duration");
const grace = document.querySelector("#payment-grace");
const summaries = {
    unpaid: "Unpaid",
    paid_valid: "Paid",
    additional_due: "Additional payment due",
};
let current = null;
let pending = false;

function formatTime(seconds) {
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function setPending(value) {
    pending = value;
    lookup.querySelector("button").disabled = value;
    payment.querySelector("button").disabled = value;
}

function clearResult() {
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
    if (!response.ok) throw new Error(data.error || "The request could not be completed.");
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
}

async function find(body, expectedReference = null) {
    if (pending) return;
    clearResult();
    notice.textContent = "";
    setPending(true);
    try {
        const started = performance.now();
        const data = await post(lookup, body);
        if (expectedReference && data.session_reference !== expectedReference) {
            notice.textContent = "The original session ended. Look up the plate again to review the new session.";
            return;
        }
        render(data, (started + performance.now()) / 2);
    } catch (error) {
        notice.textContent = error.name === "TimeoutError" ? "The lookup timed out. Try again." : error.message;
    } finally {
        setPending(false);
    }
}

function updateTimers() {
    if (!current) return;
    const elapsed = Math.floor((performance.now() - current.measuredAt) / 1000);
    duration.textContent = `Parked for ${formatTime(current.elapsed_seconds + elapsed)}`;
    grace.hidden = current.payment_state !== "paid_valid";
    if (grace.hidden) return;
    const remaining = Math.max(0, current.grace_seconds_remaining - elapsed);
    grace.textContent = remaining ? `Time to leave: ${formatTime(remaining)}` : "Exit window expired.";
    if (!remaining && !pending) {
        const body = new FormData(lookup);
        body.set("license_plate", current.license_plate);
        find(body, current.session_reference);
    }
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
    setPending(true);
    try {
        const started = performance.now();
        render(await post(payment, body), (started + performance.now()) / 2);
        notice.textContent = "Simulated payment recorded.";
    } catch (error) {
        clearResult();
        notice.textContent = error.name === "TimeoutError"
            ? "Payment could not be confirmed. Look up the plate before trying again."
            : error.message;
    } finally {
        setPending(false);
    }
});

setInterval(updateTimers, 1000);
window.addEventListener("focus", updateTimers);
