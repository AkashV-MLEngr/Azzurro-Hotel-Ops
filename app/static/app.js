let latestData = null;
let selectedRoomId = null;

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.borderColor = isError ? "#ef4444" : "#38bdf8";
  el.classList.remove("hidden");
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.classList.add("hidden"), 3500);
}

async function postJson(url, body = {}) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  return data;
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".tab-body").forEach(b => b.classList.toggle("active", b.id === `tab-${name}`));
}

function parseMinutes(hhmm) {
  if (!hhmm || !hhmm.includes(":")) return null;
  const parts = hhmm.split("T").pop().split(":");
  const h = Number(parts[0]), m = Number(parts[1]);
  if (Number.isNaN(h) || Number.isNaN(m)) return null;
  return h * 60 + m;
}

function render(data) {
  latestData = data;
  const eng = data.engine || {};
  const m = data.metrics || {};
  const c = data.controls || {};

  // Top bar
  document.getElementById("hotelTime").textContent = data.hotel_time || "--:--";
  const mins = parseMinutes(data.hotel_time);
  let pct = 0;
  if (mins !== null) {
    pct = Math.max(0, Math.min(100, ((mins - 360) / (1320 - 360)) * 100));
  }
  document.getElementById("dayProgress").style.width = `${pct}%`;

  const pill = document.getElementById("dayStatusPill");
  if (data.day_finished) {
    pill.textContent = "FINISHED";
    pill.className = "status-pill done";
  } else if (eng.connected) {
    pill.textContent = "LIVE";
    pill.className = "status-pill live";
  } else if (eng.last_error) {
    pill.textContent = "DISCONNECTED";
    pill.className = "status-pill err";
  } else {
    pill.textContent = "IDLE";
    pill.className = "status-pill";
  }

  document.getElementById("connSubtitle").textContent = eng.connected
    ? `Connected · ${eng.api_base_url} · AI ${eng.ai_enabled ? "ON" : "Rules"}`
    : (eng.last_error ? `Waiting: ${eng.last_error.slice(0, 72)}` : eng.api_base_url || "Ready");

  const st = eng.api_stats || {};
  document.getElementById("apiStatsBadge").textContent =
    `API ${st.total_requests || 0} req · ${st.rps_last_sec || 0}/${st.max_rps || 3.2} rps · ${st.last_latency_ms || 0}ms`;

  const btnEng = document.getElementById("btnEngine");
  btnEng.textContent = `Engine: ${eng.running ? "ON" : "OFF"}`;
  btnEng.className = `btn btn-toggle ${eng.running ? "on" : "off"}`;

  const btnAP = document.getElementById("btnAutoPilot");
  btnAP.textContent = `Auto-Pilot: ${c.auto_pilot ? "ON" : "OFF"}`;
  btnAP.className = `btn btn-toggle ${c.auto_pilot ? "on" : "off"}`;

  // KPIs
  document.getElementById("kpiOccupied").innerHTML = `${m.occupied || 0}<span class="kpi-sub">/20</span>`;
  document.getElementById("kpiCleanFree").textContent = m.clean_free || 0;
  document.getElementById("kpiDirty").textContent = m.dirty || 0;
  document.getElementById("kpiCleaners").innerHTML = `${m.cleaning || 0}<span class="kpi-sub">/${m.max_cleaners ?? 2}</span>`;
  document.getElementById("kpiRepair").innerHTML = `${m.repairing || 0}<span class="kpi-sub">/1</span>`;
  document.getElementById("kpiRepairQueue").textContent = `Queue: ${m.repair_queue || 0}${c.repair_paused ? " (PAUSED)" : ""}`;
  document.getElementById("kpiWaiting").textContent = m.waiting_guests || 0;
  document.getElementById("kpiMessages").textContent = m.unreplied_messages || 0;
  document.getElementById("kpiBlocked").textContent = m.blocked || 0;

  document.getElementById("kpiWaitingCard").classList.toggle("alert", (m.waiting_guests || 0) > 0);
  document.getElementById("kpiMessagesCard").classList.toggle("alert", (m.unreplied_messages || 0) > 0);
  document.getElementById("kpiBlockedCard").classList.toggle("alert", (m.blocked || 0) > 0);

  // Notices
  renderNotices(data.notices || []);

  // Room map
  renderRooms(data.rooms || [], data.bookings || []);

  // Bookings
  renderBookings(data.bookings || [], data.rooms || []);

  // Messages
  renderMessages(data.messages || [], data.bookings || []);

  // Staff controls
  document.getElementById("chkAutoAssign").checked = !!c.auto_assign;
  document.getElementById("chkAutoClean").checked = !!c.auto_clean;
  document.getElementById("chkAutoRepair").checked = !!c.auto_repair;
  document.getElementById("chkAutoReply").checked = !!c.auto_reply;
  document.getElementById("chkRepairPaused").checked = !!c.repair_paused;
  document.getElementById("selMaxCleaners").value = String(c.max_cleaners ?? 2);
  renderStaffQueues(data);

  // Logs
  renderLogs(data.activity_log || [], data.events_seen || []);
}

function renderNotices(notices) {
  const sec = document.getElementById("noticeSection");
  if (!notices.length) {
    sec.classList.add("hidden");
    sec.innerHTML = "";
    return;
  }
  sec.classList.remove("hidden");
  sec.innerHTML = notices.map(n => {
    const sugs = (n.suggested_actions || []).map(s => `<li>${esc(s)}</li>`).join("");
    return `
      <div class="notice-card ${n.resolved ? "resolved" : ""}">
        <div class="notice-top">
          <div class="notice-title">⚠ OPERATIONAL NOTICE (${esc(n.received_at || "--:--")}) ${n.resolved ? "· RESOLVED" : ""}</div>
          ${n.deadline ? `<span class="notice-deadline">Deadline: ${esc(n.deadline)}</span>` : ""}
        </div>
        <div class="notice-text">${esc(n.text)}</div>
        ${sugs ? `<ul class="notice-suggestions">${sugs}</ul>` : ""}
        <div class="notice-actions">
          ${!n.resolved ? `<button class="btn btn-warn" onclick="applyNotice('${esc(n.id)}')">Apply Suggested Plan</button>` : ""}
          ${!n.resolved ? `<button class="btn btn-ghost" onclick="resolveNotice('${esc(n.id)}')">Mark Resolved</button>` : ""}
        </div>
      </div>`;
  }).join("");
}

function renderRooms(rooms, bookings) {
  const byId = Object.fromEntries(rooms.map(r => [r.room, r]));
  const bMap = Object.fromEntries(bookings.map(b => [b.booking_id, b]));
  const grid = document.getElementById("roomGrid");

  let html = "";
  for (let floor = 4; floor >= 1; floor--) {
    const floorRooms = [];
    for (let pos = 1; pos <= 5; pos++) {
      const rid = `${floor}0${pos}`;
      if (byId[rid]) floorRooms.push(byId[rid]);
    }
    const allBlocked = floorRooms.length > 0 && floorRooms.every(r => r.blocked);
    html += `
      <div class="floor-row">
        <div class="floor-meta">
          <div>
            <div class="floor-title">Floor ${floor}</div>
            ${floor === 1 ? '<div class="floor-tag">♿ Step-free</div>' : ''}
          </div>
          <div class="floor-btns">
            <button class="btn btn-xs ${allBlocked ? "btn-primary" : "btn-danger-ghost"}" onclick="toggleFloorBlock(${floor}, ${!allBlocked})">${allBlocked ? "Unblock" : "Block"}</button>
            <button class="btn btn-xs btn-warn" onclick="evacuateFloor(${floor})">Evac</button>
          </div>
        </div>
        ${floorRooms.map(r => {
          let cls = "state-clean";
          let statusTxt = "Clean · Free";
          if (r.blocked) {
            cls = "state-blocked";
            statusTxt = `Blocked${r.block_reason ? ": " + r.block_reason.slice(0, 14) : ""}`;
          } else if (r.cleaner_inside) {
            cls = "state-cleaning";
            statusTxt = `Cleaning (${r.cleaning_started_at || ""})`;
          } else if (r.occupied_by) {
            cls = "state-occupied";
            const g = bMap[r.occupied_by]?.guest || r.occupied_by;
            statusTxt = `${g}`;
          } else if (!r.clean) {
            cls = "state-dirty";
            statusTxt = `Dirty since ${r.dirty_since || "?"}`;
          }
          const tShort = r.type === "single" ? "SGL" : r.type === "double" ? "DBL" : "FAM";
          return `
            <div class="room-card ${cls} ${r.repair_in_progress ? "has-repair" : ""}" onclick="openRoomModal('${esc(r.room)}')">
              <div class="room-top">
                <span class="room-num">${esc(r.room)}</span>
                <span class="room-type">${tShort}</span>
              </div>
              <div class="room-status">${esc(statusTxt)}</div>
              <div class="room-badges">
                ${r.floor === 1 ? '<span class="badge stepfree">♿</span>' : ''}
                ${r.repair_in_progress ? '<span class="badge repair">🔧 Repair</span>' : ''}
                ${r.no_clean ? '<span class="badge noclean">No clean</span>' : ''}
              </div>
            </div>`;
        }).join("")}
      </div>`;
  }
  grid.innerHTML = html;
}

function renderBookings(bookings, rooms) {
  document.getElementById("cntBookings").textContent = bookings.length;
  const tbody = document.getElementById("bookingsBody");
  if (!bookings.length) {
    tbody.innerHTML = '<tr><td colspan="8" style="color:var(--muted)">No bookings loaded yet.</td></tr>';
    return;
  }
  const cleanFreeRooms = rooms.filter(r => r.clean && !r.occupied_by && !r.blocked).map(r => r.room);

  tbody.innerHTML = bookings.map(b => {
    const status = (b.status || "confirmed").toLowerCase();
    const rowCls = status === "arrived" ? "row-waiting" : status === "cancelled" ? "row-cancelled" : "";
    const reasons = (b.constraints?.reasons || []).map(r => `<span class="badge constraint">${esc(r)}</span>`).join(" ");
    const when = b.arrival_time ? `In: ${b.arrival_time}` : (b.checkout_due ? `Out: ${b.checkout_due}` : "--");
    const roomLabel = b.room ? `<strong>${esc(b.room)}</strong>` : (b.planned_room ? `<span style="color:var(--muted)">plan:${esc(b.planned_room)}</span>` : "—");
    const opts = cleanFreeRooms.map(rm => `<option value="${rm}">${rm}</option>`).join("");
    return `
      <tr class="${rowCls}">
        <td><strong>${esc(b.booking_id)}</strong></td>
        <td>${esc(b.guest || "—")} ${b.step_free ? '<span class="badge stepfree">step_free</span>' : ''}</td>
        <td>${esc(b.room_type || "—")}${b.children ? ` · ${b.children} kid` : ''}</td>
        <td>${esc(when)}</td>
        <td><span class="badge">${esc(status)}</span></td>
        <td>${roomLabel}</td>
        <td>
          ${b.comment ? `<div style="margin-bottom:4px">${esc(b.comment)}</div>` : ''}
          <div>${reasons}</div>
        </td>
        <td>
          ${status !== "cancelled" && status !== "checked_out" ? `
            <select style="max-width:74px" onchange="if(this.value){quickAssign('${esc(b.booking_id)}', this.value); this.value='';}">
              <option value="">Move…</option>
              ${opts}
            </select>
          ` : ''}
        </td>
      </tr>`;
  }).join("");
}

function renderMessages(messages, bookings) {
  const unreplied = messages.filter(m => !m.replied).length;
  document.getElementById("cntMessages").textContent = unreplied ? `${unreplied}!` : messages.length;
  const bMap = Object.fromEntries(bookings.map(b => [b.booking_id, b]));
  const box = document.getElementById("messagesList");
  if (!messages.length) {
    box.innerHTML = '<div style="color:var(--muted)">No guest messages yet.</div>';
    return;
  }
  box.innerHTML = messages.map(m => {
    const b = bMap[m.booking_id] || {};
    const topics = (m.topics || []).map(t => `<span class="badge topic">${esc(t)}</span>`).join(" ");
    const cardCls = m.urgent ? "urgent" : (m.escalate ? "escalated" : "");
    return `
      <div class="msg-card ${cardCls}">
        <div class="msg-head">
          <div>
            <span class="msg-guest">${esc(b.guest || m.booking_id || "Guest")}</span>
            <span class="msg-time"> · ${esc(m.message_id)} · room ${esc(b.room || "—")} · ${esc(m.received_at || "")}</span>
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap">
            ${m.escalate ? '<span class="badge escalate">ESCALATE</span>' : ''}
            ${m.needs_repair ? `<span class="badge repair">🔧 ${esc(m.repair_room || "repair")}</span>` : ''}
            ${topics}
            <span class="badge">${m.replied ? "Replied" : "PENDING"}</span>
          </div>
        </div>
        <div class="msg-text">${esc(m.text)}</div>
        ${m.reply_text ? `<div class="msg-reply"><strong>Reply (${esc(m.replied_at || "")} · ${esc(m.source || "")}):</strong> ${esc(m.reply_text)}</div>` : ''}
        ${m.error ? `<div style="color:#fca5a5;font-size:11px;margin-top:4px">Error: ${esc(m.error)}</div>` : ''}
      </div>`;
  }).join("");
}

function renderStaffQueues(data) {
  const cFlight = Object.entries(data.cleaning_in_flight || {});
  const rFlight = Object.entries(data.repair_in_flight || {});
  const rQueue = data.repair_queue || [];
  document.getElementById("staffQueues").innerHTML = `
    <div style="margin-bottom:10px">
      <strong>Cleaners Active (${cFlight.length}/${data.controls?.max_cleaners ?? 2}):</strong>
      ${cFlight.length ? cFlight.map(([rm, ts]) => `<span class="badge">Room ${esc(rm)} (since ${esc(ts)})</span>`).join(" ") : '<span style="color:var(--muted)"> Idle</span>'}
    </div>
    <div style="margin-bottom:10px">
      <strong>Repair Active (${rFlight.length}/1):</strong>
      ${rFlight.length ? rFlight.map(([rm, info]) => `<span class="badge repair">Room ${esc(rm)} (since ${esc(info.started_at)})</span>`).join(" ") : '<span style="color:var(--muted)"> Idle</span>'}
    </div>
    <div>
      <strong>Repair Queue (${rQueue.length}):</strong>
      ${rQueue.length ? `<ul style="margin:6px 0 0 18px;font-size:12px">${rQueue.map(j => `<li>P${j.priority} · Room ${esc(j.room)} — ${esc(j.reason)} (${esc(j.requested_at)})</li>`).join("")}</ul>` : '<span style="color:var(--muted)"> Empty</span>'}
    </div>`;
}

function renderLogs(logs, events) {
  document.getElementById("activityLog").innerHTML = logs.map(l =>
    `<div class="log-line ${esc(l.level)}"><span class="t">${esc(l.hotel_time)}</span><span class="cat">[${esc(l.category)}]</span>${esc(l.message)}</div>`
  ).join("") || '<div style="color:var(--muted)">No activity yet.</div>';

  document.getElementById("eventsLog").innerHTML = events.map(e =>
    `<div class="log-line"><span class="t">#${e.event_id} ${esc(e.occurred_at)}</span><span class="cat">${esc(e.type)}</span>${esc(JSON.stringify(e.data))}</div>`
  ).join("") || '<div style="color:var(--muted)">No events received yet.</div>';
}

// Room Modal
function openRoomModal(roomId) {
  if (!latestData) return;
  const r = (latestData.rooms || []).find(x => x.room === roomId);
  if (!r) return;
  selectedRoomId = roomId;
  document.getElementById("modalTitle").textContent = `Room ${r.room} (${r.type.toUpperCase()} · Floor ${r.floor})`;
  document.getElementById("modalBody").innerHTML = `
    <div>Status: <strong>${r.blocked ? "BLOCKED" : r.cleaner_inside ? "CLEANING" : r.occupied_by ? "OCCUPIED by " + esc(r.occupied_by) : r.clean ? "CLEAN & FREE" : "DIRTY"}</strong></div>
    <div>Clean: ${r.clean ? "Yes" : "No"} · Cleaner inside: ${r.cleaner_inside ? "Yes" : "No"} · Repair in progress: ${r.repair_in_progress ? "Yes" : "No"}</div>
    ${r.dirty_since ? `<div>Dirty since: ${esc(r.dirty_since)}</div>` : ""}
    ${r.block_reason ? `<div>Block reason: ${esc(r.block_reason)}</div>` : ""}
    <div class="modal-actions">
      <button class="btn btn-primary" onclick="roomActionClean('${esc(r.room)}')">Clean Room</button>
      <button class="btn btn-ghost" onclick="roomActionRepair('${esc(r.room)}')">Send Repair</button>
      <button class="btn ${r.blocked ? "btn-primary" : "btn-danger"}" onclick="roomActionBlock('${esc(r.room)}', ${!r.blocked})">${r.blocked ? "Unblock" : "Block Room"}</button>
      <button class="btn btn-warn" onclick="roomActionNoClean('${esc(r.room)}', ${!r.no_clean})">${r.no_clean ? "Allow Clean" : "Do Not Clean"}</button>
    </div>`;
  document.getElementById("roomModal").classList.remove("hidden");
}

function closeRoomModal(ev) {
  if (!ev || ev.target.id === "roomModal") {
    document.getElementById("roomModal").classList.add("hidden");
  }
}

// Actions
async function toggleControl(key) {
  if (!latestData) return;
  const cur = key === "engine_running" ? latestData.engine?.running : latestData.controls?.[key];
  await setControl(key, !cur);
}

async function setControl(key, value) {
  try {
    await postJson("/api/control/toggle", { key, value });
    showToast(`Updated ${key} → ${value}`);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function forceSync() {
  try { await postJson("/api/control/sync"); showToast("Synced with hotel API"); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function resetState() {
  if (!confirm("Reset local hotel state & event cursor for a new day?")) return;
  try { await postJson("/api/control/reset"); showToast("State reset"); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function applyNotice(id) {
  try {
    const res = await postJson(`/api/notices/${encodeURIComponent(id)}/apply`);
    showToast(`Plan applied: ${(res.results || []).join(" | ") || "Done"}`);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function resolveNotice(id) {
  try { await postJson(`/api/notices/${encodeURIComponent(id)}/resolve`); showToast("Notice marked resolved"); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function toggleFloorBlock(floor, blocked) {
  try {
    await postJson("/api/control/block_floor", { floor, blocked, reason: blocked ? `Floor ${floor} blocked manually` : "" });
    showToast(`Floor ${floor} ${blocked ? "blocked" : "unblocked"}`);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function evacuateFloor(floor) {
  if (!confirm(`Block Floor ${floor} and move all staying guests to suitable clean free rooms?`)) return;
  try {
    const res = await postJson("/api/control/evacuate_floor", { floor });
    showToast(`Evacuated floor ${floor}: ${(res.results || []).length} updates`);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function roomActionClean(room) {
  try { await postJson("/api/manual/clean", { room }); showToast(`Cleaner dispatched to ${room}`); closeRoomModal(); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function roomActionRepair(room) {
  try { await postJson("/api/manual/repair", { room }); showToast(`Repair dispatched to ${room}`); closeRoomModal(); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function roomActionBlock(room, blocked) {
  try { await postJson("/api/control/block_room", { room, blocked, reason: "Manual block" }); showToast(`Room ${room} ${blocked ? "blocked" : "unblocked"}`); closeRoomModal(); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function roomActionNoClean(room, no_clean) {
  try { await postJson("/api/control/no_clean", { room, no_clean }); showToast(`Room ${room} no_clean=${no_clean}`); closeRoomModal(); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function quickAssign(booking_id, room) {
  try { await postJson("/api/manual/assign", { booking_id, room }); showToast(`Assigned ${booking_id} → ${room}`); fetchDashboard(); }
  catch (e) { showToast(e.message, true); }
}

async function manualAssign() {
  try {
    const booking_id = document.getElementById("manAssignBooking").value.trim();
    const room = document.getElementById("manAssignRoom").value.trim();
    const res = await postJson("/api/manual/assign", { booking_id, room });
    showToast(`Assigned ${booking_id} → ${room}`);
    document.getElementById("rawOutput").textContent = JSON.stringify(res, null, 2);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function manualClean() {
  try {
    const room = document.getElementById("manRoomNum").value.trim();
    const res = await postJson("/api/manual/clean", { room });
    showToast(`Clean dispatched: ${room}`);
    document.getElementById("rawOutput").textContent = JSON.stringify(res, null, 2);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function manualRepair() {
  try {
    const room = document.getElementById("manRoomNum").value.trim();
    const res = await postJson("/api/manual/repair", { room });
    showToast(`Repair dispatched: ${room}`);
    document.getElementById("rawOutput").textContent = JSON.stringify(res, null, 2);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function manualReply() {
  try {
    const message_id = document.getElementById("manReplyMsgId").value.trim();
    const text = document.getElementById("manReplyText").value.trim();
    const topics = [...document.querySelectorAll("#topicsPicker input:checked")].map(i => i.value);
    const escalate = document.getElementById("manReplyEscalate").checked;
    const res = await postJson("/api/manual/reply", { message_id, text, topics, escalate });
    showToast(`Reply sent to ${message_id}`);
    document.getElementById("rawOutput").textContent = JSON.stringify(res, null, 2);
    fetchDashboard();
  } catch (e) { showToast(e.message, true); }
}

async function sendRawApi() {
  try {
    const method = document.getElementById("rawMethod").value;
    const path = document.getElementById("rawPath").value.trim();
    const rawBody = document.getElementById("rawBody").value.trim();
    const body = rawBody ? JSON.parse(rawBody) : undefined;
    const res = await postJson("/api/manual/raw", { method, path, body });
    document.getElementById("rawOutput").textContent = JSON.stringify(res.response, null, 2);
    showToast(`${method} ${path} OK`);
    fetchDashboard();
  } catch (e) {
    document.getElementById("rawOutput").textContent = `ERROR: ${e.message}`;
    showToast(e.message, true);
  }
}

async function fetchDashboard() {
  try {
    const resp = await fetch("/api/dashboard");
    if (!resp.ok) return;
    const data = await resp.json();
    render(data);
  } catch (_) {}
}

fetchDashboard();
setInterval(fetchDashboard, 1200);
