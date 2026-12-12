"use strict";

const root = document.querySelector("#admin-root");
const overviewUrl = root.dataset.overviewUrl;
const csrfToken = root.dataset.csrf;

const banner = document.querySelector("#status-banner");
const syncStatus = document.querySelector("#sync-status");

let state = null;
let serverClock = null;
let mutationPending = false;
let overviewRequest = 0;
let bannerTimer = null;

function formatRon(bani) {
    return `${(Number(bani || 0) / 100).toFixed(2)} RON`;
}

function formatDuration(seconds) {
    const safe = Math.max(0, Math.floor(seconds));
    const hours = Math.floor(safe / 3600);
    const minutes = Math.floor((safe % 3600) / 60);
    const secs = String(safe % 60).padStart(2, "0");
    return hours > 0
        ? `${hours}:${String(minutes).padStart(2, "0")}:${secs}`
        : `${minutes}:${secs}`;
}

function formatTimestamp(ts) {
    if (!ts) return "—";
    return new Date(ts * 1000).toLocaleString("en-GB");
}

function showBanner(text, kind = "info") {
    clearTimeout(bannerTimer);
    banner.textContent = text;
    banner.className = `status-banner visible ${kind}`;
    if (kind === "success" || kind === "info") {
        bannerTimer = setTimeout(() => {
            banner.className = "status-banner";
        }, 6000);
    }
}

function badge(text, tone = "") {
    const span = document.createElement("span");
    span.className = tone ? `badge ${tone}` : "badge";
    span.textContent = text;
    return span;
}

function statusTone(status) {
    switch (status) {
        case "available":
        case "paid_valid":
        case "executed":
        case "confirmed":
        case "completed":
        case "admin":
            return "green";
        case "reserved":
        case "pending":
        case "active":
        case "used":
        case "waiting":
        case "open":
            return "yellow";
        case "occupied":
        case "unpaid":
        case "additional_due":
        case "failed":
        case "fault":
        case "cancelled":
        case "expired":
            return "red";
        default:
            return "";
    }
}

function makeButton(label, onClick, { cls = "", disabled = false } = {}) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = label;
    if (cls) btn.className = cls;
    btn.disabled = disabled || mutationPending;
    btn.addEventListener("click", onClick);
    return btn;
}

function emptyRow(colspan, message) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = colspan;
    td.className = "muted";
    td.textContent = message;
    tr.append(td);
    return tr;
}

function cell(content, cls = "") {
    const td = document.createElement("td");
    if (cls) td.className = cls;
    if (content instanceof Node) {
        td.append(content);
    } else if (Array.isArray(content)) {
        for (const item of content) td.append(item);
    } else {
        td.textContent = content ?? "—";
    }
    return td;
}

async function requestJson(url, options = {}, timeoutMs = 10000) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
        const response = await fetch(url, { cache: "no-store", ...options, signal: controller.signal });
        const data = response.headers.get("content-type")?.includes("application/json")
            ? await response.json()
            : null;
        return { response, data };
    } finally {
        clearTimeout(timeout);
    }
}

async function postAction(url, fields, successMessage) {
    if (mutationPending) return null;
    mutationPending = true;
    overviewRequest += 1;
    const body = new FormData();
    body.set("csrf_token", csrfToken);
    for (const [key, value] of Object.entries(fields || {})) {
        if (value !== undefined && value !== null) body.set(key, String(value));
    }
    try {
        const { response, data } = await requestJson(url, { method: "POST", body });
        if (response.status === 401 || response.status === 403) {
            showBanner(data?.error || "Admin session expired. Sign in again.", "error");
            return null;
        }
        if (!response.ok) {
            showBanner(data?.error || `Request failed (${response.status}).`, "error");
            return null;
        }
        const message = typeof successMessage === "function" ? successMessage(data) : successMessage;
        if (message) showBanner(message, "success");
        return data;
    } catch (error) {
        showBanner(
            error.name === "AbortError" ? "Request timed out." : "Network error while contacting server.",
            "error"
        );
        return null;
    } finally {
        mutationPending = false;
        await refreshOverview();
    }
}

// --- Rendering ---
function renderKpis(data) {
    const s = data.stats;
    document.querySelector("#kpi-spots").textContent = `${s.spots_available} / ${s.spots_total}`;
    document.querySelector("#kpi-spots-detail").textContent =
        `${s.spots_reserved} res · ${s.spots_occupied} occ · ${s.spots_unknown} unk`;
    document.querySelector("#kpi-reservations").textContent = String(s.active_reservations);
    document.querySelector("#kpi-entry-auths").textContent = `Live entry holds: ${s.live_entry_authorizations}`;
    document.querySelector("#kpi-sessions").textContent = String(s.unfinished_sessions);
    document.querySelector("#kpi-exit-auths").textContent = `Pending exits: ${s.live_exit_authorizations}`;
    document.querySelector("#kpi-revenue").textContent = formatRon(s.total_revenue_bani);
    document.querySelector("#kpi-payments-count").textContent = `${s.total_payments} payments`;
    document.querySelector("#kpi-users").textContent = `${s.total_users} (${s.total_admins} admin)`;
    document.querySelector("#kpi-vehicles").textContent = `${s.active_vehicles} active vehicles`;

    const hw = data.hardware.status;
    const hwVal = document.querySelector("#kpi-hardware");
    const hwSub = document.querySelector("#kpi-hardware-sub");
    if (!hw) {
        hwVal.textContent = "Offline";
        hwSub.textContent = "Worker not reported";
    } else if (!hw.worker_online) {
        hwVal.textContent = hw.is_fresh ? "Stopped" : "Stale";
        hwSub.textContent = `Last update ${hw.age_seconds}s ago`;
    } else {
        hwVal.textContent = hw.armed ? "Armed" : "Disarmed";
        hwSub.textContent = `Mega: ${hw.mega_connected ? "OK" : "Down"} · Uno: ${hw.uno_connected ? "OK" : "Down"}`;
    }
}

function renderSpots(data) {
    const grid = document.querySelector("#spots-grid");
    grid.replaceChildren();
    for (const spot of data.spots) {
        const card = document.createElement("div");
        card.className = "spot-card";
        card.dataset.status = spot.status;

        const top = document.createElement("div");
        top.className = "spot-card-top";
        const title = document.createElement("span");
        title.className = "spot-title";
        title.textContent = spot.spot_number;
        top.append(title, badge(spot.status, statusTone(spot.status)));

        const sensor = document.createElement("div");
        sensor.className = "spot-meta";
        const rawText = spot.raw_is_occupied === null ? "Unknown" : (spot.raw_is_occupied ? "Occupied (1)" : "Free (0)");
        const freshText = spot.is_occupied === null && spot.raw_is_occupied !== null ? " [STALE]" : "";
        sensor.textContent = `Sensor: ${rawText}${freshText}`;

        const updated = document.createElement("div");
        updated.className = "muted";
        updated.textContent = `Updated: ${formatTimestamp(spot.raw_updated_at)}`;

        const holder = document.createElement("div");
        holder.className = "spot-meta";
        if (spot.holder) {
            const h = spot.holder;
            holder.textContent = `Held by ${h.license_plate} (${h.type.replace("_", " ")} · ${h.owner})`;
        } else {
            holder.textContent = "No logical allocation";
        }

        const actions = document.createElement("div");
        actions.className = "spot-actions";
        actions.append(
            makeButton("Set Free", () =>
                postAction(`/api/admin/spots/${spot.spot_number}/sensor`, { state: "free" },
                    `${spot.spot_number} sensor set to Free.`),
                { cls: "btn-sm btn-primary" }
            ),
            makeButton("Set Occupied", () =>
                postAction(`/api/admin/spots/${spot.spot_number}/sensor`, { state: "occupied" },
                    `${spot.spot_number} sensor set to Occupied.`),
                { cls: "btn-sm btn-danger" }
            ),
            makeButton("Set Unknown", () =>
                postAction(`/api/admin/spots/${spot.spot_number}/sensor`, { state: "unknown" },
                    `${spot.spot_number} sensor cleared to Unknown.`),
                { cls: "btn-sm" }
            )
        );

        card.append(top, sensor, updated, holder, actions);
        grid.append(card);
    }

    const cfg = data.config;
    const cfgList = document.querySelector("#config-list");
    cfgList.replaceChildren();
    const entries = [
        ["Tariff", `${formatRon(cfg.tariff_bani_per_hour)} / hour`],
        ["Exit Grace Window", `${cfg.exit_grace_seconds}s (${Math.round(cfg.exit_grace_seconds / 60)} min)`],
        ["Reservation Arrival Window", `${cfg.arrival_window_seconds}s (${Math.round(cfg.arrival_window_seconds / 60)} min)`],
        ["Sensor Max Age", cfg.sensor_max_age_seconds ? `${cfg.sensor_max_age_seconds}s` : "Disabled (untimed)"],
        ["Entry Auth Timeout", cfg.entry_timeout_seconds ? `${cfg.entry_timeout_seconds}s` : "Invalid"],
        ["Exit Auth Timeout", cfg.exit_timeout_seconds ? `${cfg.exit_timeout_seconds}s` : "Invalid"],
    ];
    for (const [label, value] of entries) {
        const box = document.createElement("div");
        box.className = "config-item";
        const dt = document.createElement("dt");
        dt.textContent = label;
        const dd = document.createElement("dd");
        dd.textContent = value;
        box.append(dt, dd);
        cfgList.append(box);
    }
}

function renderHardware(data) {
    const hw = data.hardware.status;
    const label = document.querySelector("#hw-updated-label");
    const grid = document.querySelector("#hw-telemetry");
    grid.replaceChildren();

    if (!hw) {
        label.textContent = "No worker telemetry recorded in database yet.";
        const box = document.createElement("div");
        box.className = "hw-box";
        box.textContent = "Start `python -m hardware.sync_sensors` on the Raspberry Pi to publish live Mega/Uno/lane status and execute queued commands.";
        grid.append(box);
    } else {
        label.textContent = `Last heartbeat: ${formatTimestamp(hw.updated_at)} (${hw.age_seconds}s ago)`;

        const linkBox = document.createElement("div");
        linkBox.className = "hw-box";
        const h1 = document.createElement("h3");
        h1.textContent = "Worker & Serial Links";
        linkBox.append(h1);
        for (const [k, ok, yesText, noText] of [
            ["Worker", hw.worker_online, "Online", hw.is_fresh ? "Offline" : "Stale"],
            ["Supervised", hw.supervised, "Enabled", "Sensors Only"],
            ["Interlock", hw.armed, "Armed", "Disarmed"],
            ["Arduino Mega", hw.mega_connected, "Connected", "Disconnected"],
            ["Arduino Uno LEDs", hw.uno_connected, "Connected", "Disconnected"],
        ]) {
            const kv = document.createElement("div");
            kv.className = "hw-kv";
            const key = document.createElement("span");
            key.textContent = k;
            kv.append(key, badge(ok ? yesText : noText, ok ? "green" : "red"));
            linkBox.append(kv);
        }
        grid.append(linkBox);

        for (const [title, sensor, phase, fault] of [
            ["Entry Lane (Barrier 0)", hw.entry_sensor, hw.entry_phase, hw.entry_fault],
            ["Exit Lane (Barrier 1)", hw.exit_sensor, hw.exit_phase, hw.exit_fault],
        ]) {
            const laneBox = document.createElement("div");
            laneBox.className = "hw-box";
            const h = document.createElement("h3");
            h.textContent = title;
            laneBox.append(h);

            const sRow = document.createElement("div");
            sRow.className = "hw-kv";
            const sLbl = document.createElement("span");
            sLbl.textContent = "Ultrasonic sensor";
            const sVal = sensor === null ? badge("Unknown", "red")
                : (sensor ? badge("Car Detected", "yellow") : badge("Clear", "green"));
            sRow.append(sLbl, sVal);

            const pRow = document.createElement("div");
            pRow.className = "hw-kv";
            const pLbl = document.createElement("span");
            pLbl.textContent = "Phase";
            pRow.append(pLbl, badge(phase, statusTone(phase)));

            laneBox.append(sRow, pRow);
            if (fault) {
                const f = document.createElement("p");
                f.className = "muted";
                f.textContent = `Fault: ${fault}`;
                laneBox.append(f);
            }
            grid.append(laneBox);
        }

        const eventBox = document.createElement("div");
        eventBox.className = "hw-box";
        const eh = document.createElement("h3");
        eh.textContent = "Last Hardware Event";
        const ev = document.createElement("p");
        ev.className = "mono";
        ev.textContent = hw.last_event || "None";
        eventBox.append(eh, ev);
        grid.append(eventBox);
    }

    const tbody = document.querySelector("#hw-commands-body");
    tbody.replaceChildren();
    if (!data.hardware.commands.length) {
        tbody.append(emptyRow(7, "No hardware commands queued yet."));
        return;
    }
    for (const cmd of data.hardware.commands) {
        const tr = document.createElement("tr");
        tr.append(
            cell(cmd.id),
            cell(cmd.command, "mono"),
            cell(cmd.payload || "—", "mono"),
            cell(cmd.requested_by_username || "—"),
            cell(badge(cmd.status, statusTone(cmd.status))),
            cell(cmd.result_message || "—"),
            cell(formatTimestamp(cmd.processed_at || cmd.created_at))
        );
        tbody.append(tr);
    }
}

function renderSessionsAndAuths(data) {
    const activeBody = document.querySelector("#active-sessions-body");
    const completedBody = document.querySelector("#completed-sessions-body");
    activeBody.replaceChildren();
    completedBody.replaceChildren();

    const active = data.sessions.filter(s => s.status !== "completed");
    const completed = data.sessions.filter(s => s.status === "completed");

    if (!active.length) {
        activeBody.append(emptyRow(8, "No active parking sessions."));
    } else {
        for (const s of active) {
            const tr = document.createElement("tr");
            const durSpan = document.createElement("span");
            durSpan.dataset.entry = s.entry_time;
            durSpan.textContent = formatDuration(s.elapsed_seconds);

            const payWrap = document.createElement("div");
            payWrap.append(badge(s.payment_state.replace("_", " "), statusTone(s.payment_state)));
            if (s.payment_state === "paid_valid") {
                const graceEl = document.createElement("div");
                graceEl.className = "muted";
                graceEl.dataset.exitDeadline = data.server_now + s.grace_seconds_remaining;
                graceEl.textContent = `Grace: ${formatDuration(s.grace_seconds_remaining)}`;
                payWrap.append(graceEl);
            }

            const actions = document.createElement("div");
            actions.className = "actions-cell";
            if (s.payment_state !== "paid_valid") {
                actions.append(makeButton(`Pay ${formatRon(s.amount_due_bani)}`, () =>
                    postAction(`/api/admin/sessions/${s.id}/pay`, {},
                        `Payment recorded for ${s.license_plate}.`),
                    { cls: "btn-sm btn-primary" }
                ));
            }
            actions.append(
                makeButton("Waive (0 RON)", () =>
                    postAction(`/api/admin/sessions/${s.id}/pay`, { amount_bani: 0 },
                        `Waived / extended exit grace for ${s.license_plate}.`),
                    { cls: "btn-sm" }
                ),
                makeButton("Authorize Exit", () =>
                    postAction("/api/admin/exit/authorize", { license_plate: s.license_plate },
                        `Exit authorized for ${s.license_plate}.`),
                    { cls: "btn-sm btn-warn" }
                ),
                makeButton("Force Complete", () => {
                    if (!window.confirm(`Manually complete session #${s.id} (${s.license_plate})?`)) return;
                    postAction(`/api/admin/sessions/${s.id}/complete`, {},
                        `Session #${s.id} (${s.license_plate}) completed.`);
                }, { cls: "btn-sm btn-danger" })
            );

            tr.append(
                cell(s.id),
                cell(s.license_plate, "mono"),
                cell(s.spot_number),
                cell(s.username || "Guest"),
                cell(durSpan),
                cell(payWrap),
                cell(formatRon(s.amount_due_bani)),
                cell(actions)
            );
            activeBody.append(tr);
        }
    }

    if (!completed.length) {
        completedBody.append(emptyRow(8, "No completed parking sessions."));
    } else {
        for (const s of completed) {
            const tr = document.createElement("tr");
            tr.append(
                cell(s.id),
                cell(s.license_plate, "mono"),
                cell(s.spot_number),
                cell(s.username || "Guest"),
                cell(formatTimestamp(s.entry_time)),
                cell(formatTimestamp(s.exit_time)),
                cell(formatDuration(s.elapsed_seconds)),
                cell(formatRon(s.total_paid_bani))
            );
            completedBody.append(tr);
        }
    }

    // Entry authorizations
    const entryBody = document.querySelector("#entry-auths-body");
    entryBody.replaceChildren();
    if (!data.entry_authorizations.length) {
        entryBody.append(emptyRow(5, "No entry authorizations recorded."));
    } else {
        for (const a of data.entry_authorizations) {
            const tr = document.createElement("tr");
            let stateBadge;
            if (a.session_id) stateBadge = badge("confirmed", "green");
            else if (a.is_live) stateBadge = badge("live hold", "yellow");
            else if (a.closed_at) stateBadge = badge("closed", "");
            else stateBadge = badge("expired", "red");

            const actions = document.createElement("div");
            actions.className = "actions-cell";
            if (a.is_live) {
                actions.append(
                    makeButton("Confirm", () =>
                        postAction(`/api/admin/entry/${encodeURIComponent(a.id)}/confirm`, {},
                            res => `Confirmed entry for ${a.license_plate} (session #${res.session_id}).`),
                        { cls: "btn-sm btn-primary" }
                    ),
                    makeButton("Close", () =>
                        postAction(`/api/admin/entry/${encodeURIComponent(a.id)}/close`, {},
                            `Closed entry authorization for ${a.license_plate}.`),
                        { cls: "btn-sm btn-danger" }
                    )
                );
            } else if (!a.closed_at && !a.session_id) {
                actions.append(makeButton("Close", () =>
                    postAction(`/api/admin/entry/${encodeURIComponent(a.id)}/close`, {},
                        `Closed expired entry hold for ${a.license_plate}.`),
                    { cls: "btn-sm" }
                ));
            } else {
                actions.textContent = "—";
            }

            tr.append(
                cell(a.license_plate, "mono"),
                cell(a.spot_number),
                cell(stateBadge),
                cell(a.session_id ? `#${a.session_id}` : "—"),
                cell(actions)
            );
            entryBody.append(tr);
        }
    }

    // Exit authorizations
    const exitBody = document.querySelector("#exit-auths-body");
    exitBody.replaceChildren();
    if (!data.exit_authorizations.length) {
        exitBody.append(emptyRow(5, "No exit authorizations recorded."));
    } else {
        for (const a of data.exit_authorizations) {
            const tr = document.createElement("tr");
            const displayStatus = a.status === "pending" && !a.is_live ? "expired (pending)" : a.status;
            const actions = document.createElement("div");
            actions.className = "actions-cell";
            if (a.status === "pending") {
                if (a.is_live) {
                    actions.append(makeButton("Confirm", () =>
                        postAction(`/api/admin/exit/${encodeURIComponent(a.id)}/confirm`, {},
                            `Confirmed exit for ${a.license_plate}.`),
                        { cls: "btn-sm btn-primary" }
                    ));
                }
                actions.append(makeButton("Expire", () =>
                    postAction(`/api/admin/exit/${encodeURIComponent(a.id)}/expire`, {},
                        `Expired exit permit for ${a.license_plate}.`),
                    { cls: "btn-sm btn-danger" }
                ));
            } else {
                actions.textContent = "—";
            }
            tr.append(
                cell(a.license_plate, "mono"),
                cell(a.spot_number),
                cell(badge(displayStatus, statusTone(a.is_live ? "pending" : a.status))),
                cell(`#${a.session_id}`),
                cell(actions)
            );
            exitBody.append(tr);
        }
    }
}

function renderReservations(data) {
    const tbody = document.querySelector("#reservations-body");
    tbody.replaceChildren();
    if (!data.reservations.length) {
        tbody.append(emptyRow(8, "No reservations found."));
        return;
    }
    for (const r of data.reservations) {
        const tr = document.createElement("tr");
        const expEl = document.createElement("span");
        if (r.status === "active") {
            expEl.dataset.expires = r.expires_at;
            expEl.textContent = formatDuration(Math.max(0, r.expires_at - data.server_now));
        } else {
            expEl.textContent = formatTimestamp(r.expires_at);
        }

        const actions = document.createElement("div");
        actions.className = "actions-cell";
        if (r.status === "active") {
            actions.append(makeButton("Cancel", () =>
                postAction(`/api/admin/reservations/${r.id}/cancel`, {},
                    `Cancelled reservation #${r.id} (${r.spot_number}).`),
                { cls: "btn-sm btn-danger", disabled: r.has_live_entry_auth }
            ));
        } else {
            actions.textContent = "—";
        }

        tr.append(
            cell(r.id),
            cell(r.username),
            cell(r.spot_number),
            cell(r.license_plate, "mono"),
            cell(badge(r.status, statusTone(r.status))),
            cell(formatTimestamp(r.created_at)),
            cell(expEl),
            cell(actions)
        );
        tbody.append(tr);
    }
}

function syncUserSelects(data) {
    const resUser = document.querySelector("#res-user-select");
    const vehUser = document.querySelector("#veh-user-select");
    for (const select of [resUser, vehUser]) {
        const prev = select.value;
        select.replaceChildren();
        for (const u of data.users) {
            select.add(new Option(`${u.username} (${u.email})`, String(u.id)));
        }
        if (data.users.some(u => String(u.id) === prev)) {
            select.value = prev;
        }
    }
    syncReservationVehicles();
}

function syncReservationVehicles() {
    if (!state) return;
    const selectedUserId = Number(document.querySelector("#res-user-select").value);
    const select = document.querySelector("#res-vehicle-select");
    const prev = select.value;
    select.replaceChildren(new Option("Use license plate field", ""));
    const activeVehicles = state.vehicles.filter(v => v.user_id === selectedUserId && !v.is_archived);
    for (const v of activeVehicles) {
        select.add(new Option(v.license_plate, String(v.id)));
    }
    if (activeVehicles.some(v => String(v.id) === prev)) {
        select.value = prev;
    }
}

function renderUsersAndVehicles(data) {
    syncUserSelects(data);

    const usersBody = document.querySelector("#users-body");
    usersBody.replaceChildren();
    if (!data.users.length) {
        usersBody.append(emptyRow(9, "No users found."));
    } else {
        for (const u of data.users) {
            const tr = document.createElement("tr");
            const isSelf = u.id === data.current_admin_id;
            const actions = document.createElement("div");
            actions.className = "actions-cell";
            if (u.role === "admin") {
                const disabled = isSelf || data.stats.total_admins <= 1;
                actions.append(makeButton(isSelf ? "Current Admin" : "Demote to User", () => {
                    if (!window.confirm(`Remove admin privileges from ${u.username}?`)) return;
                    postAction(`/api/admin/users/${u.id}/role`, { role: "user" },
                        `Demoted ${u.username} to user.`);
                }, { cls: "btn-sm btn-danger", disabled }));
            } else {
                actions.append(makeButton("Promote to Admin", () =>
                    postAction(`/api/admin/users/${u.id}/role`, { role: "admin" },
                        `Promoted ${u.username} to admin.`),
                    { cls: "btn-sm btn-primary" }
                ));
            }
            tr.append(
                cell(u.id),
                cell(u.username),
                cell(u.email),
                cell(badge(u.role, statusTone(u.role))),
                cell(u.active_vehicles),
                cell(u.active_reservations),
                cell(u.active_sessions),
                cell(formatTimestamp(u.created_at)),
                cell(actions)
            );
            usersBody.append(tr);
        }
    }

    const vehBody = document.querySelector("#vehicles-body");
    vehBody.replaceChildren();
    if (!data.vehicles.length) {
        vehBody.append(emptyRow(6, "No vehicles saved."));
    } else {
        for (const v of data.vehicles) {
            const tr = document.createElement("tr");
            const actions = document.createElement("div");
            actions.className = "actions-cell";
            if (v.is_archived) {
                actions.append(makeButton("Reactivate", () =>
                    postAction("/api/admin/vehicles", { user_id: v.user_id, license_plate: v.license_plate },
                        `Reactivated ${v.license_plate} for ${v.username}.`),
                    { cls: "btn-sm btn-primary" }
                ));
            } else {
                actions.append(makeButton("Archive", () =>
                    postAction(`/api/admin/vehicles/${v.id}/archive`, {},
                        `Archived ${v.license_plate}.`),
                    { cls: "btn-sm btn-danger" }
                ));
            }
            tr.append(
                cell(v.id),
                cell(v.username),
                cell(v.license_plate, "mono"),
                cell(badge(v.is_archived ? "archived" : "active", v.is_archived ? "" : "green")),
                cell(formatTimestamp(v.created_at)),
                cell(actions)
            );
            vehBody.append(tr);
        }
    }
}

function renderPayments(data) {
    document.querySelector("#payments-total-label").textContent =
        `Total: ${formatRon(data.stats.total_revenue_bani)} across ${data.stats.total_payments} payment(s)`;
    const tbody = document.querySelector("#payments-body");
    tbody.replaceChildren();
    if (!data.payments.length) {
        tbody.append(emptyRow(9, "No payments recorded yet."));
        return;
    }
    for (const p of data.payments) {
        const tr = document.createElement("tr");
        tr.append(
            cell(p.id),
            cell(`#${p.session_id}`),
            cell(p.license_plate, "mono"),
            cell(p.spot_number),
            cell(p.username || "Guest"),
            cell(formatRon(p.amount_bani)),
            cell(formatTimestamp(p.paid_at)),
            cell(formatTimestamp(p.valid_until)),
            cell(badge(p.session_status, statusTone(p.session_status)))
        );
        tbody.append(tr);
    }
}

function renderAll(data) {
    state = data;
    renderKpis(data);
    renderSpots(data);
    renderHardware(data);
    renderSessionsAndAuths(data);
    renderReservations(data);
    renderUsersAndVehicles(data);
    renderPayments(data);
    updateCountdowns();
}

function updateCountdowns() {
    if (!serverClock) return;
    const now = serverClock.seconds + (performance.now() - serverClock.measuredAt) / 1000;
    for (const el of document.querySelectorAll("[data-entry]")) {
        el.textContent = formatDuration(Math.max(0, now - Number(el.dataset.entry)));
    }
    for (const el of document.querySelectorAll("[data-exit-deadline]")) {
        const rem = Math.max(0, Math.ceil(Number(el.dataset.exitDeadline) - now));
        el.textContent = rem ? `Grace: ${formatDuration(rem)}` : "Exit window expired";
    }
    for (const el of document.querySelectorAll("[data-expires]")) {
        const rem = Math.max(0, Math.ceil(Number(el.dataset.expires) - now));
        el.textContent = rem ? `Expires in ${formatDuration(rem)}` : "Expired";
    }
}

async function refreshOverview() {
    if (mutationPending) return;
    const reqId = ++overviewRequest;
    const started = performance.now();
    try {
        const { response, data } = await requestJson(overviewUrl);
        if (reqId !== overviewRequest) return;
        if (response.status === 401 || response.status === 403) {
            syncStatus.textContent = "Session expired";
            showBanner(data?.error || "Administrator session expired. Sign in again.", "error");
            return;
        }
        if (!response.ok || !data) throw new Error("Invalid overview response");
        serverClock = { seconds: data.server_now, measuredAt: (started + performance.now()) / 2 };
        syncStatus.textContent = `Synced at ${new Date(data.server_now * 1000).toLocaleTimeString("en-GB")}`;
        renderAll(data);
    } catch {
        if (reqId === overviewRequest) {
            syncStatus.textContent = "Connection error";
        }
    }
}

// --- Tabs ---
const tabButtons = Array.from(document.querySelectorAll(".tab-btn"));
const tabPanels = Array.from(document.querySelectorAll(".tab-panel"));
function activateTab(name) {
    for (const btn of tabButtons) {
        btn.setAttribute("aria-selected", String(btn.dataset.tab === name));
    }
    for (const panel of tabPanels) {
        panel.hidden = panel.dataset.panel !== name;
    }
}
for (const btn of tabButtons) {
    btn.addEventListener("click", () => activateTab(btn.dataset.tab));
}

// --- Static Form & Control Handlers ---
document.querySelector("#refresh-now").addEventListener("click", () => refreshOverview());

for (const btn of document.querySelectorAll("[data-hw-cmd]")) {
    btn.addEventListener("click", () => {
        const command = btn.dataset.hwCmd;
        const lane = btn.dataset.hwLane || "";
        if ((command === "barrier_open" || command === "barrier_close") &&
            !window.confirm(`Send ${command.replace("_", " ").toUpperCase()} for ${lane} barrier?`)) {
            return;
        }
        postAction("/api/admin/hardware/command", { command, lane },
            `Queued hardware command: ${command}${lane ? ` (${lane})` : ""}.`);
    });
}

document.querySelector("#hw-plate-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const ok = await postAction("/api/admin/hardware/command", {
        command: "submit_plate",
        lane: form.elements.lane.value,
        license_plate: form.elements.license_plate.value,
    }, "Queued plate submission to hardware lane.");
    if (ok) form.elements.license_plate.value = "";
});

const lcdForm = document.querySelector("#hw-lcd-form");
function updateLcdPreview() {
    const l1 = lcdForm.elements.line1.value;
    const l2 = lcdForm.elements.line2.value;
    document.querySelector("#lcd-l1-count").textContent = String(l1.length);
    document.querySelector("#lcd-l2-count").textContent = String(l2.length);
    document.querySelector("#lcd-preview").textContent =
        `${l1.padEnd(16, " ").slice(0, 16)}\n${l2.padEnd(16, " ").slice(0, 16)}`;
}
lcdForm.elements.line1.addEventListener("input", updateLcdPreview);
lcdForm.elements.line2.addEventListener("input", updateLcdPreview);
lcdForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const ok = await postAction("/api/admin/hardware/command", {
        command: "lcd_message",
        line1: lcdForm.elements.line1.value,
        line2: lcdForm.elements.line2.value,
    }, "Queued custom LCD message.");
    if (ok) {
        lcdForm.reset();
        updateLcdPreview();
    }
});

document.querySelector("#entry-auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const ok = await postAction("/api/admin/entry/authorize", {
        license_plate: form.elements.license_plate.value,
    }, res => `Authorized entry for ${res.authorization.license_plate}.`);
    if (ok) form.reset();
});

document.querySelector("#exit-auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const ok = await postAction("/api/admin/exit/authorize", {
        license_plate: form.elements.license_plate.value,
    }, "Authorized exit permit.");
    if (ok) form.reset();
});

document.querySelector("#res-user-select").addEventListener("change", syncReservationVehicles);
const resForm = document.querySelector("#admin-reservation-form");
resForm.elements.vehicle_id.addEventListener("change", () => {
    if (resForm.elements.vehicle_id.value) resForm.elements.license_plate.value = "";
});
resForm.elements.license_plate.addEventListener("input", () => {
    if (resForm.elements.license_plate.value.trim()) resForm.elements.vehicle_id.value = "";
});
resForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const ok = await postAction("/api/admin/reservations", {
        user_id: resForm.elements.user_id.value,
        spot_number: resForm.elements.spot_number.value,
        vehicle_id: resForm.elements.vehicle_id.value,
        license_plate: resForm.elements.license_plate.value,
        arrival_window_seconds: resForm.elements.arrival_window_seconds.value,
    }, res => `Created reservation #${res.reservation_id}.`);
    if (ok) {
        resForm.elements.license_plate.value = "";
        resForm.elements.vehicle_id.value = "";
        resForm.elements.arrival_window_seconds.value = "";
    }
});

document.querySelector("#expire-reservations-btn").addEventListener("click", () => {
    postAction("/api/admin/reservations/expire", {},
        res => `Expired ${res.expired_count} overdue reservation(s).`);
});

document.querySelector("#create-user-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const ok = await postAction("/api/admin/users", {
        username: form.elements.username.value,
        email: form.elements.email.value,
        password: form.elements.password.value,
        role: form.elements.role.value,
    }, res => `Created ${res.user.role} account '${res.user.username}'.`);
    if (ok) form.reset();
});

document.querySelector("#add-vehicle-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const ok = await postAction("/api/admin/vehicles", {
        user_id: form.elements.user_id.value,
        license_plate: form.elements.license_plate.value,
    }, "Saved vehicle to user account.");
    if (ok) form.elements.license_plate.value = "";
});

window.addEventListener("focus", () => refreshOverview());
updateLcdPreview();
refreshOverview();
setInterval(refreshOverview, 4000);
setInterval(updateCountdowns, 1000);
