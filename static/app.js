/* AnotherMe Diary shell. All untrusted text is rendered with textContent, never innerHTML. */
"use strict";

import {
  formatEntryDate,
  localDayKey,
  pad,
  shiftBacklogDate,
  todayIso,
} from "./dates.js";

const state = {
  view: "entries",
  query: "",
  entry: null,
  historyOpen: false,
  newPrivate: false,
  selectedDate: "",
  attachments: [],
};
const byId = (id) => document.getElementById(id);
const PAGE_SIZE = 50;
const RECORD_TAP_MS = 350;

function element(tag, attributes = {}, children = []) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name === "text") node.textContent = value;
    else if (name === "class") node.className = value;
    else node.setAttribute(name, value);
  }
  for (const child of children) node.append(child);
  return node;
}

function svgElement(tag, attributes = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  return node;
}

function apiUrl(path) {
  return new URL(path, document.baseURI);
}

let csrfToken = null;

function coreBase() {
  // Core serves the app at /apps/<id>/; the CSRF token lives on Core's own API.
  const marker = window.location.pathname.indexOf("/apps/");
  return marker > 0 ? window.location.pathname.slice(0, marker + 1) : "/";
}

async function csrfTokenValue() {
  if (csrfToken) return csrfToken;
  const core = new URL(coreBase(), window.location.origin);
  const response = await fetch(new URL("api/v1/auth/session", core), {
    credentials: "same-origin",
  });
  if (!response.ok) throw new Error("The Core session is not available.");
  const body = await response.json();
  csrfToken = body.csrf_token;
  return csrfToken;
}

async function request(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { ...(options.headers || {}) };
  if (options.body && !(options.body instanceof FormData)) {
    headers["Content-Type"] = headers["Content-Type"] || "application/json";
  }
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    headers["X-CSRF-Token"] = await csrfTokenValue();
  }
  const response = await fetch(apiUrl(path), { ...options, headers });
  const text = await response.text();
  const body = text ? JSON.parse(text) : null;
  if (!response.ok) {
    const detail = body && body.detail;
    const message =
      typeof detail === "string"
        ? detail
        : detail && detail.message
          ? detail.message
          : `Request failed (${response.status})`;
    throw new Error(message);
  }
  return body;
}

function setStatus(message) {
  byId("status").textContent = message || "";
}

function setEntryStatus(message) {
  byId("entry-status").textContent = message || "";
}

function browserTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

function derivedTitle(transcript, recordedAt) {
  const first = (transcript || "").trim().split("\n")[0].trim();
  if (first) return first.slice(0, 300);
  const date = recordedAt ? new Date(recordedAt) : new Date();
  const chosen = Number.isNaN(date.getTime()) ? new Date() : date;
  return `${chosen.getFullYear()}-${pad(chosen.getMonth() + 1)}-${pad(chosen.getDate())}`;
}

/* -- habit line (client-side only) ------------------------------------------- */

function computeStreak(dayKeys) {
  const days = new Set(dayKeys);
  const now = new Date();
  const cursor = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (!days.has(localDayKey(cursor))) cursor.setDate(cursor.getDate() - 1);
  let count = 0;
  while (days.has(localDayKey(cursor))) {
    count += 1;
    cursor.setDate(cursor.getDate() - 1);
  }
  return { count, todayDone: days.has(localDayKey(now)) };
}

async function refreshHabit() {
  try {
    // shortcut: streak reads only the latest 200 ordinary entries; revisit if histories grow past the API page cap.
    const body = await request("api/v1/entries?limit=200&offset=0");
    const days = new Set();
    for (const item of body.items) {
      const recorded = new Date(item.recorded_at);
      if (!Number.isNaN(recorded.getTime())) days.add(localDayKey(recorded));
    }
    const { count, todayDone } = computeStreak(days);
    byId("habit").classList.toggle("is-done", todayDone);
    byId("streak").textContent = count > 0 ? `${count}-day streak` : "Start a streak today";
    byId("today-status").textContent = todayDone ? "Today: done" : "Today: not yet";
  } catch {
    byId("habit").classList.remove("is-done");
    byId("streak").textContent = "Streak unavailable";
    byId("today-status").textContent = "Today: —";
  }
}

/* -- date chip and capture settings ------------------------------------------ */

function updateDateChip() {
  const button = byId("entry-date");
  const label = byId("entry-date-label");
  const nextLabel = state.selectedDate ? formatEntryDate(state.selectedDate) : "Today";
  if (label.textContent !== nextLabel) {
    label.textContent = nextLabel;
    label.classList.remove("is-entering");
    void label.offsetWidth;
    label.classList.add("is-entering");
  }
  button.classList.toggle("is-active", Boolean(state.selectedDate));
  button.classList.toggle("is-backlog", Boolean(state.selectedDate));
  byId("date-next").disabled = !state.selectedDate;
  button.setAttribute(
    "aria-label",
    state.selectedDate
      ? `Entry date: ${nextLabel}. Change date for a backlog entry.`
      : "Entry date: Today. Change date for a backlog entry.",
  );
}

function stepSelectedDate(delta) {
  state.selectedDate = shiftBacklogDate(state.selectedDate, delta);
  updateDateChip();
  closeDateEditor(false);
}

function closeDateEditor(returnFocus) {
  byId("date-editor").hidden = true;
  byId("entry-date").setAttribute("aria-expanded", "false");
  if (returnFocus) byId("entry-date").focus();
}

function resetSelectedDate() {
  state.selectedDate = "";
  updateDateChip();
  closeDateEditor(false);
}

function recordedAtFromSelection() {
  if (!state.selectedDate) return null;
  const [year, month, day] = state.selectedDate.split("-").map(Number);
  if (!year || !month || !day) return null;
  const now = new Date();
  const local = new Date(
    year,
    month - 1,
    day,
    now.getHours(),
    now.getMinutes(),
    now.getSeconds(),
    now.getMilliseconds(),
  );
  if (Number.isNaN(local.getTime()) || localDayKey(local) === todayIso()) return null;
  return local.toISOString();
}

function updatePrivateBanner() {
  byId("private-banner").hidden = !state.newPrivate;
}

function resetNewPrivate() {
  state.newPrivate = false;
  byId("new-private").checked = false;
  updatePrivateBanner();
}

/* -- voice recording --------------------------------------------------------- */

let recording = null;
let recordingStarting = false;
let pendingPress = null;

function pickRecordingMime() {
  if (typeof MediaRecorder === "undefined") return "";
  const types = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/ogg;codecs=opus",
    "audio/ogg",
    "audio/mp4",
  ];
  for (const type of types) {
    if (MediaRecorder.isTypeSupported(type)) return type;
  }
  return "";
}

function formatDuration(milliseconds) {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  return `${Math.floor(seconds / 60)}:${pad(seconds % 60)}`;
}

function updateRecordTimer() {
  if (!recording) return;
  byId("record-timer").textContent = formatDuration(performance.now() - recording.startedAt);
}

function resetRecordUi() {
  const button = byId("record-button");
  button.classList.remove("recording");
  button.setAttribute("aria-pressed", "false");
  button.setAttribute(
    "aria-label",
    "Record voice note: hold to record and release to stop, or tap to start and tap again to stop",
  );
  byId("record-timer").hidden = true;
  byId("record-timer").textContent = "0:00";
}

function setRecordingLatched(latched) {
  if (!recording) return;
  recording.latched = latched;
  const button = byId("record-button");
  button.setAttribute("aria-label", latched ? "Stop recording" : "Recording: release to stop");
}

async function startRecording() {
  if (recording || recordingStarting) return false;
  if (
    !navigator.mediaDevices ||
    typeof navigator.mediaDevices.getUserMedia !== "function" ||
    typeof MediaRecorder === "undefined"
  ) {
    setStatus("Voice recording is not available in this browser.");
    return false;
  }
  recordingStarting = true;
  let stream = null;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const mimeType = pickRecordingMime();
    let mediaRecorder;
    try {
      mediaRecorder = mimeType
        ? new MediaRecorder(stream, { mimeType })
        : new MediaRecorder(stream);
    } catch {
      stream.getTracks().forEach((track) => track.stop());
      setStatus("Could not start recording.");
      return false;
    }
    const rec = {
      mediaRecorder,
      stream,
      chunks: [],
      startedAt: performance.now(),
      timerId: null,
      latched: false,
      stopping: false,
      finished: false,
      mimeType: mediaRecorder.mimeType || mimeType || "audio/webm",
    };
    recording = rec;
    mediaRecorder.addEventListener("dataavailable", (event) => {
      if (event.data && event.data.size > 0) rec.chunks.push(event.data);
    });
    mediaRecorder.addEventListener("stop", () => finishRecording(rec));
    const button = byId("record-button");
    button.classList.add("recording");
    button.setAttribute("aria-pressed", "true");
    button.setAttribute("aria-label", "Recording: release to stop");
    byId("record-timer").hidden = false;
    byId("record-timer").textContent = "0:00";
    rec.timerId = setInterval(updateRecordTimer, 250);
    mediaRecorder.start();
    setStatus("Recording…");
    return true;
  } catch (error) {
    if (stream) stream.getTracks().forEach((track) => track.stop());
    if (error && error.name === "NotAllowedError") {
      setStatus("Microphone permission was denied.");
    } else if (error && error.name === "NotFoundError") {
      setStatus("No microphone was found.");
    } else {
      setStatus("Could not start recording.");
    }
    return false;
  } finally {
    recordingStarting = false;
  }
}

function stopRecording() {
  if (!recording || recording.stopping) return;
  recording.stopping = true;
  try {
    if (recording.mediaRecorder.state !== "inactive") recording.mediaRecorder.stop();
    else finishRecording(recording);
  } catch {
    finishRecording(recording);
  }
}

function finishRecording(rec) {
  if (rec.finished) return;
  rec.finished = true;
  if (rec.timerId) clearInterval(rec.timerId);
  rec.stream.getTracks().forEach((track) => track.stop());
  if (recording === rec) recording = null;
  if (pendingPress) pendingPress = null;
  resetRecordUi();
  const mimeType = rec.mimeType || "audio/webm";
  const blob = new Blob(rec.chunks, { type: mimeType.split(";")[0].trim() || "audio/webm" });
  if (!blob.size) {
    setStatus("Nothing was recorded.");
    return;
  }
  uploadVoice(blob, mimeType);
}

function extensionForMime(mime) {
  const base = (mime || "").split(";")[0].trim().toLowerCase();
  if (base === "audio/mp4") return ["m4a", "audio/mp4"];
  if (base === "audio/ogg") return ["ogg", "audio/ogg"];
  if (base === "audio/mpeg") return ["mp3", "audio/mpeg"];
  if (base === "audio/wav" || base === "audio/x-wav") return ["wav", "audio/wav"];
  return ["webm", "audio/webm"];
}

async function uploadVoice(blob, mime) {
  const [extension, type] = extensionForMime(mime);
  const file = new File([blob], `voice-note-${Date.now()}.${extension}`, { type });
  const form = new FormData();
  const recordedAt = recordedAtFromSelection();
  form.set("title", derivedTitle("", recordedAt || new Date().toISOString()));
  if (recordedAt) form.set("recorded_at", recordedAt);
  form.set("timezone", browserTimezone());
  form.set("private", String(state.newPrivate));
  form.set("audio_retained", "true");
  form.set("audio", file, file.name);
  setStatus("Saving voice note…");
  try {
    await request("api/v1/entries", { method: "POST", body: form });
    const wasPrivate = state.newPrivate;
    resetSelectedDate();
    resetNewPrivate();
    setStatus(
      wasPrivate
        ? "Private voice note saved."
        : "Voice note saved. Open it in History to queue transcription.",
    );
    await refreshAfterChange();
  } catch (error) {
    setStatus(error.message);
  }
}

function beginPress(event) {
  const button = byId("record-button");
  if (event.button !== undefined && event.button !== 0) return;
  if (recording) {
    if (recording.latched) {
      event.preventDefault();
      stopRecording();
    }
    return;
  }
  if (recordingStarting || pendingPress) return;
  event.preventDefault();
  try {
    button.setPointerCapture(event.pointerId);
  } catch {
    // Pointer capture is best effort.
  }
  pendingPress = {
    pointerId: event.pointerId,
    start: performance.now(),
    released: false,
    duration: 0,
  };
  startRecording().then((started) => {
    if (!started) {
      pendingPress = null;
      return;
    }
    const pending = pendingPress;
    if (!pending) {
      stopRecording();
      return;
    }
    if (pending.released) {
      pendingPress = null;
      if (pending.duration < RECORD_TAP_MS) setRecordingLatched(true);
      else stopRecording();
    }
  });
}

function endPress(event) {
  if (!pendingPress || event.pointerId !== pendingPress.pointerId) return;
  const duration = performance.now() - pendingPress.start;
  try {
    byId("record-button").releasePointerCapture(event.pointerId);
  } catch {
    // Pointer capture is best effort.
  }
  if (recordingStarting) {
    pendingPress.released = true;
    pendingPress.duration = duration;
    return;
  }
  pendingPress = null;
  if (!recording) return;
  if (duration < RECORD_TAP_MS) setRecordingLatched(true);
  else stopRecording();
}

/* -- attachments and written capture ----------------------------------------- */

function isAudioFile(file) {
  if (file.type && file.type.toLowerCase().startsWith("audio/")) return true;
  return /\.(wav|mp3|ogg|webm|m4a)$/i.test(file.name || "");
}

function renderAttachments() {
  const list = byId("attachment-list");
  list.replaceChildren();
  list.hidden = state.attachments.length === 0;
  state.attachments.forEach((file, index) => {
    const item = element("li", { class: "attachment" });
    item.append(element("span", { class: "attachment-name", text: file.name }));
    const remove = element("button", {
      type: "button",
      "aria-label": `Remove ${file.name}`,
      text: "×",
    });
    remove.addEventListener("click", () => {
      state.attachments.splice(index, 1);
      renderAttachments();
    });
    item.append(remove);
    list.append(item);
  });
}

function growNote() {
  const area = byId("note-text");
  area.style.height = "auto";
  area.style.height = `${Math.min(area.scrollHeight, 128)}px`;
}

function clearComposer() {
  const note = byId("note-text");
  note.value = "";
  note.style.height = "";
  state.attachments = [];
  renderAttachments();
}

async function submitComposer(event) {
  event.preventDefault();
  const text = byId("note-text").value.trim();
  const files = state.attachments;
  const nonAudio = files.filter((file) => !isAudioFile(file));
  if (nonAudio.length) {
    setStatus("Pictures and other files aren't supported yet. Only audio files can be attached.");
    return;
  }
  if (files.length > 1) {
    setStatus("Attach one audio file per entry.");
    return;
  }
  if (!text && files.length === 0) {
    setStatus("Write a note or attach an audio file first.");
    return;
  }
  const send = byId("send-note");
  send.disabled = true;
  try {
    const form = new FormData();
    const recordedAt = recordedAtFromSelection();
    form.set("title", derivedTitle(text, recordedAt || new Date().toISOString()));
    if (recordedAt) form.set("recorded_at", recordedAt);
    form.set("timezone", browserTimezone());
    form.set("private", String(state.newPrivate));
    form.set("audio_retained", "true");
    if (text) form.set("transcript", text);
    if (files.length) form.set("audio", files[0], files[0].name);
    await request("api/v1/entries", { method: "POST", body: form });
    const wasPrivate = state.newPrivate;
    clearComposer();
    resetSelectedDate();
    resetNewPrivate();
    setStatus(wasPrivate ? "Saved as private." : "Entry saved.");
    await refreshAfterChange();
  } catch (error) {
    setStatus(error.message);
  } finally {
    send.disabled = false;
  }
}

/* -- history list ------------------------------------------------------------ */

let listRequest = 0;
let detailRequest = 0;
const loaded = { items: [], total: 0, nextOffset: 0 };

function voiceBadge() {
  const badge = element("span", { class: "entry-voice" });
  const svg = svgElement("svg", {
    viewBox: "0 0 24 24",
    width: "12",
    height: "12",
    "aria-hidden": "true",
    focusable: "false",
  });
  svg.append(
    svgElement("rect", {
      x: "9",
      y: "3",
      width: "6",
      height: "11",
      rx: "3",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "1.5",
    }),
    svgElement("path", {
      d: "M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "1.5",
      "stroke-linecap": "round",
    }),
  );
  badge.append(svg, element("span", { class: "visually-hidden", text: "Voice recording" }));
  return badge;
}

function entryButton(entry, index) {
  const button = element("button", {
    type: "button",
    class: `entry state-${entry.processing_state}${entry.is_private ? " is-private" : ""}`,
  });
  const recorded = new Date(entry.recorded_at);
  const meta = element("span", { class: "entry-meta" });
  meta.append(
    element("time", {
      datetime: entry.recorded_at,
      text: Number.isNaN(recorded.getTime())
        ? ""
        : recorded.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
    }),
    element("span", { class: "entry-state", text: entry.processing_state }),
  );
  if (entry.audio_path) meta.append(voiceBadge());
  if (entry.is_private) meta.append(element("span", { class: "entry-private", text: "private" }));
  const main = element("span", { class: "entry-main" });
  main.append(
    meta,
    element("strong", { class: "entry-title", text: entry.title }),
  );
  if (entry.transcript) {
    main.append(element("span", { class: "entry-excerpt", text: entry.transcript.slice(0, 160) }));
  }
  button.append(
    element("span", { class: "entry-index", "aria-hidden": "true", text: String(index) }),
    main,
  );
  button.addEventListener("click", () => openEntry(entry.id));
  return button;
}

function renderEntries(items) {
  const container = byId("view");
  container.replaceChildren();
  const groups = new Map();
  for (const entry of items) {
    const day = new Date(entry.recorded_at).toLocaleDateString();
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day).push(entry);
  }
  let index = 0;
  for (const [day, entries] of groups) {
    container.append(element("h2", { class: "group-heading", text: day }));
    for (const entry of entries) {
      index += 1;
      container.append(entryButton(entry, index));
    }
  }
}

function renderLoading() {
  const container = byId("view");
  byId("load-more").hidden = true;
  if (!container.children.length) {
    container.append(element("p", { class: "loading", text: "Loading entries…" }));
  }
}

function renderEmpty() {
  const container = byId("view");
  container.replaceChildren();
  const empty = element("div", { class: "empty" });
  empty.append(
    element("p", {
      text: state.query ? "No entries match." : state.view === "private" ? "No private entries yet." : "Nothing here yet.",
    }),
  );
  const cta = element("button", { type: "button", text: "Capture an entry" });
  cta.addEventListener("click", () => {
    showCapture();
    byId("note-text").focus();
  });
  empty.append(cta);
  container.append(empty);
}

function renderQueryNote() {
  const note = byId("query-note");
  const clear = byId("clear-query");
  note.hidden = !state.query;
  clear.hidden = !state.query;
  note.textContent = state.query ? `Search: “${state.query}”` : "";
}

function updatePrivateNotice() {
  byId("private-notice").hidden = state.view !== "private";
  byId("view-entries").setAttribute("aria-pressed", String(state.view === "entries"));
  byId("view-private").setAttribute("aria-pressed", String(state.view === "private"));
}

function syncSearchInput() {
  byId("search").value = state.query;
  renderQueryNote();
}

async function load(offset = 0) {
  const token = ++listRequest;
  const loadMore = byId("load-more");
  const previousLoadMoreHidden = loadMore.hidden;
  const view = byId("view");
  view.setAttribute("aria-busy", "true");
  if (offset === 0) renderLoading();
  renderQueryNote();
  const params = new URLSearchParams({
    limit: String(PAGE_SIZE),
    offset: String(offset),
  });
  if (state.query) params.set("q", state.query);
  try {
    let body;
    if (state.view === "private") {
      if (!state.query) {
        params.set("private", "true");
        body = await request(`api/v1/entries?${params}`);
      } else {
        body = await request(`api/v1/private/search?${params}`);
      }
    } else {
      body = await request(`api/v1/entries?${params}`);
    }
    if (token !== listRequest) return;
    loaded.items = offset === 0 ? body.items : loaded.items.concat(body.items);
    loaded.total = body.total;
    loaded.nextOffset = offset + body.items.length;
    const mayHaveMore = body.items.length === PAGE_SIZE;
    if (loaded.items.length) renderEntries(loaded.items);
    else renderEmpty();
    // Private search reports only the current window as its total, so a full page means "maybe more".
    const windowOnly = state.view === "private" && Boolean(state.query);
    byId("history-count").textContent = windowOnly
      ? `Showing ${loaded.items.length}${mayHaveMore ? "+" : ""}`
      : `Showing ${loaded.items.length} of ${loaded.total}`;
    byId("load-more").hidden = windowOnly
      ? !mayHaveMore
      : loaded.items.length >= loaded.total;
  } catch (error) {
    if (token === listRequest) {
      setStatus(error.message);
      // A failed refresh must not take the paging control away with it.
      loadMore.hidden = previousLoadMoreHidden;
      if (offset === 0 && !loaded.items.length) {
        byId("view").replaceChildren();
        byId("history-count").textContent = "Could not load entries.";
      }
    }
  } finally {
    if (token === listRequest) view.removeAttribute("aria-busy");
  }
}

function showHistory() {
  state.historyOpen = true;
  byId("capture").hidden = true;
  byId("history-screen").hidden = false;
  byId("history-toggle").setAttribute("aria-expanded", "true");
  byId("history-toggle").setAttribute("aria-label", "Back to capture");
  byId("icon-history").setAttribute("hidden", "");
  byId("icon-back").removeAttribute("hidden");
  updatePrivateNotice();
  syncSearchInput();
  setStatus("");
  load(0);
}

function showCapture() {
  state.historyOpen = false;
  byId("capture").hidden = false;
  byId("history-screen").hidden = true;
  byId("history-toggle").setAttribute("aria-expanded", "false");
  byId("history-toggle").setAttribute("aria-label", "History");
  byId("icon-history").removeAttribute("hidden");
  byId("icon-back").setAttribute("hidden", "");
  setStatus("");
  refreshHabit();
}

function setView(view) {
  state.view = view;
  state.query = "";
  syncSearchInput();
  updatePrivateNotice();
}

async function refreshAfterChange() {
  await Promise.all([
    refreshHabit(),
    state.historyOpen ? load(0) : Promise.resolve(),
  ]);
}

/* -- entry sheet ------------------------------------------------------------- */

const ENTRY_PANELS = {
  summary: "panel-summary",
  transcript: "panel-transcript",
  voice: "panel-voice",
};
const ENTRY_TABS = {
  summary: "tab-summary",
  transcript: "tab-transcript",
  voice: "tab-voice",
};

function selectEntryPanel(name) {
  for (const [key, panelId] of Object.entries(ENTRY_PANELS)) {
    byId(panelId).hidden = key !== name;
  }
  for (const [key, tabId] of Object.entries(ENTRY_TABS)) {
    byId(tabId).setAttribute("aria-pressed", String(key === name));
  }
}

function hideEntryPanels() {
  for (const panelId of Object.values(ENTRY_PANELS)) byId(panelId).hidden = true;
  for (const tabId of Object.values(ENTRY_TABS)) byId(tabId).setAttribute("aria-pressed", "false");
}

function configureEntryContent(entry) {
  const hasTranscript = Boolean(entry.transcript && entry.transcript.trim());
  const hasVoice = Boolean(entry.audio_path);
  byId("tab-summary").disabled = true;
  byId("tab-transcript").disabled = !hasTranscript;
  byId("tab-voice").disabled = !hasVoice;
  byId("entry-empty").hidden = hasTranscript;
  byId("entry-empty-text").textContent = hasVoice
    ? "No transcript yet."
    : "No transcript or voice recording yet.";
  if (hasTranscript) selectEntryPanel("transcript");
  else if (hasVoice) selectEntryPanel("voice");
  else hideEntryPanels();
}

function localInputValue(value) {
  if (!value) return "";
  const date = new Date(value);
  const offset = date.getTimezoneOffset() * 60000;
  return new Date(date.getTime() - offset).toISOString().slice(0, 16);
}

function growTranscript() {
  const area = byId("transcript");
  if (!area.scrollHeight) return;
  area.style.height = "auto";
  area.style.height = `${area.scrollHeight}px`;
}

function showEntryActions(entry) {
  const privacy = byId("toggle-private");
  privacy.hidden = false;
  privacy.textContent = entry.is_private ? "Make public" : "Make private";
  const hasAudio = Boolean(entry.audio_path);
  byId("retranscribe").hidden = entry.is_private || !hasAudio;
  byId("retry").hidden = entry.is_private || entry.processing_state !== "failed";
  byId("voice-actions").hidden = byId("retranscribe").hidden && byId("retry").hidden;
  byId("delete-entry").hidden = false;
}

async function openEntry(id) {
  const token = ++detailRequest;
  try {
    const entry = await request(`api/v1/entries/${id}`);
    if (token !== detailRequest) return;
    state.entry = entry;
    byId("entry-title").textContent = "Edit entry";
    byId("title").value = entry.title;
    byId("recorded_at").value = localInputValue(entry.recorded_at);
    byId("timezone").value = entry.timezone;
    byId("transcript").value = entry.transcript;
    byId("audio-retained").checked = entry.audio_retained;
    byId("history").hidden = false;
    byId("entry-details").open = false;
    setEntryStatus("");
    const warning = byId("disclosure-warning");
    warning.hidden = !(entry.is_private && entry.last_external_disclosure_at);
    warning.textContent = entry.last_external_disclosure_at
      ? `This entry was processed externally at ${entry.last_external_disclosure_at} before it was made private; that disclosure cannot be retracted.`
      : "";
    showEntryActions(entry);
    const audio = byId("entry-audio");
    if (entry.audio_path) {
      audio.src = `api/v1/entries/${entry.id}/audio`;
      audio.hidden = false;
      byId("voice-empty").hidden = true;
    } else {
      audio.removeAttribute("src");
      audio.hidden = true;
      byId("voice-empty").hidden = false;
    }
    configureEntryContent(entry);
    byId("entry-dialog").showModal();
    growTranscript();
    await showRevisions(entry.id);
    if (token !== detailRequest) return;
    await showExtractions(entry);
  } catch (error) {
    if (token !== detailRequest) return;
    if (byId("entry-dialog").open) setEntryStatus(error.message);
    else setStatus(error.message);
  }
}

async function showExtractions(entry) {
  const section = byId("extractions");
  const list = byId("extraction-list");
  list.replaceChildren();
  section.hidden = entry.is_private;
  if (entry.is_private) return;
  try {
    const body = await request(`api/v1/extractions?entry_id=${entry.id}`);
    // A slower response for an entry the dialog has moved on from must not repaint it.
    if (!state.entry || state.entry.id !== entry.id) return;
    for (const item of body.items) list.append(extractionRow(entry, item));
  } catch (error) {
    setEntryStatus(error.message);
  }
}

function extractionRow(entry, item) {
  const row = element("li", { class: "extraction" });
  row.dataset.extractionId = item.id;
  const checkbox = element("input", {
    type: "checkbox",
    value: item.id,
    "aria-label": `Select ${item.text}`,
  });
  checkbox.checked = item.state === "accepted";
  const body = element("span", { class: "extraction-body" });
  const text = element("span", { class: "extraction-text", text: item.text });
  body.append(
    element("span", { class: "extraction-meta" }, [
      element("span", { text: item.kind }),
      element("span", { text: item.state }),
    ]),
    text,
  );
  const menu = element("select", { "aria-label": `Action for ${item.text}` });
  menu.append(
    element("option", { value: "", text: "Actions" }),
    element("option", { value: "accept", text: "Accept" }),
    element("option", { value: "reject", text: "Reject" }),
    element("option", { value: "private", text: "Make private" }),
  );
  menu.addEventListener("change", () => {
    const action = menu.value;
    menu.value = "";
    if (action) transitionItem(entry, item.id, action);
  });
  const edit = element("button", { type: "button", text: "Edit" });
  edit.addEventListener("click", () => startExtractionEdit(row, entry, item, text, menu, edit));
  row.append(checkbox, body, menu, edit);
  return row;
}

function startExtractionEdit(row, entry, item, textNode, menu, editButton) {
  const input = element("input", { type: "text", "aria-label": `Edit ${item.kind}` });
  input.value = item.text;
  const save = element("button", { type: "button", text: "Save" });
  const cancel = element("button", { type: "button", text: "Cancel" });
  textNode.replaceWith(input);
  menu.hidden = true;
  editButton.hidden = true;
  row.append(save, cancel);
  input.focus();
  cancel.addEventListener("click", () => showExtractions(entry));
  save.addEventListener("click", () => {
    const text = input.value.trim();
    if (!text) {
      input.focus();
      return;
    }
    transitionItem(entry, item.id, "edit", { text });
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      save.click();
    } else if (event.key === "Escape") {
      event.preventDefault();
      cancel.click();
    }
  });
}

const EXTRACTION_MESSAGES = {
  accept: "Item accepted.",
  reject: "Item rejected.",
  private: "Item made private.",
  edit: "Item saved.",
};

async function transitionItem(entry, itemId, action, payload) {
  try {
    await request(`api/v1/extractions/${itemId}/${action}`, {
      method: "POST",
      body: payload ? JSON.stringify(payload) : undefined,
    });
    setEntryStatus(EXTRACTION_MESSAGES[action] || "Item updated.");
    await showExtractions(entry);
    // The re-render replaced the row that had focus; put focus back on it.
    const row = [...byId("extraction-list").querySelectorAll(".extraction")].find(
      (item) => item.dataset.extractionId === itemId,
    );
    const target = row ? row.querySelector("input, select, button") : byId("entry-status");
    if (target) target.focus();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

async function showRevisions(entryId) {
  const list = byId("revisions");
  list.replaceChildren();
  try {
    const body = await request(`api/v1/entries/${entryId}/revisions`);
    if (!state.entry || state.entry.id !== entryId) return;
    for (const revision of body.items) {
      list.append(
        element("li", {
          text: `${revision.created_at} (${revision.actor}): ${revision.text.slice(0, 160)}`,
        }),
      );
    }
  } catch (error) {
    setEntryStatus(error.message);
  }
}

async function saveEntry(event) {
  event.preventDefault();
  if (!state.entry) return;
  const button = byId("save-entry");
  button.disabled = true;
  button.textContent = "Saving…";
  setEntryStatus("");
  try {
    const id = state.entry.id;
    const transcript = byId("transcript").value;
    const title =
      byId("title").value.trim() || derivedTitle(transcript, byId("recorded_at").value);
    const payload = {
      title,
      timezone: byId("timezone").value || "UTC",
      audio_retained: byId("audio-retained").checked,
    };
    if (byId("recorded_at").value) {
      payload.recorded_at = new Date(byId("recorded_at").value).toISOString();
    }
    await request(`api/v1/entries/${id}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
    if (transcript !== state.entry.transcript) {
      await request(`api/v1/entries/${id}/transcript`, {
        method: "POST",
        body: JSON.stringify({ text: transcript }),
      });
    }
    byId("entry-dialog").close();
    setStatus("Saved.");
    await refreshAfterChange();
  } catch (error) {
    setEntryStatus(error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Save";
  }
}

async function queueTranscription() {
  if (!state.entry) return;
  try {
    const body = await request(`api/v1/entries/${state.entry.id}/retranscribe`, {
      method: "POST",
    });
    setEntryStatus(`Transcription ${body.state}.`);
    await refreshAfterChange();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

async function retryTranscription() {
  if (!state.entry) return;
  try {
    const body = await request(`api/v1/entries/${state.entry.id}/retry`, {
      method: "POST",
    });
    setEntryStatus(`Transcription ${body.state}.`);
    await refreshAfterChange();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

async function togglePrivate() {
  if (!state.entry) return;
  try {
    const body = await request(`api/v1/entries/${state.entry.id}/privacy`, {
      method: "POST",
      body: JSON.stringify({ private: !state.entry.is_private }),
    });
    state.entry = body.entry;
    showEntryActions(body.entry);
    const warning = byId("disclosure-warning");
    if (body.warning) {
      warning.hidden = false;
      warning.textContent = body.warning;
    } else {
      warning.hidden = true;
      warning.textContent = "";
    }
    setEntryStatus(
      body.entry.is_private ? "Moved to the private area." : "Left the private area.",
    );
    await showExtractions(body.entry);
    await refreshAfterChange();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

async function deleteEntry() {
  if (!state.entry) return;
  if (!window.confirm("Delete this entry?")) return;
  try {
    await request(`api/v1/entries/${state.entry.id}`, { method: "DELETE" });
    byId("entry-dialog").close();
    state.entry = null;
    setStatus("Entry deleted.");
    await refreshAfterChange();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

/* -- event wiring ------------------------------------------------------------ */

byId("history-toggle").addEventListener("click", () => {
  if (state.historyOpen) showCapture();
  else showHistory();
});

byId("open-more").addEventListener("click", () => {
  byId("search").value = state.query;
  byId("new-private").checked = state.newPrivate;
  updatePrivateNotice();
  byId("more-dialog").showModal();
});

byId("close-more").addEventListener("click", () => byId("more-dialog").close());

byId("view-entries").addEventListener("click", () => {
  setView("entries");
  byId("more-dialog").close();
  showHistory();
});

byId("view-private").addEventListener("click", () => {
  setView("private");
  byId("more-dialog").close();
  showHistory();
});

byId("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  state.query = byId("search").value.trim();
  byId("more-dialog").close();
  showHistory();
});

byId("clear-query").addEventListener("click", () => {
  state.query = "";
  syncSearchInput();
  load(0);
});

byId("new-private").addEventListener("change", () => {
  state.newPrivate = byId("new-private").checked;
  updatePrivateBanner();
});

byId("date-previous").addEventListener("click", () => stepSelectedDate(-1));
byId("date-next").addEventListener("click", () => stepSelectedDate(1));

byId("entry-date").addEventListener("click", () => {
  const editor = byId("date-editor");
  const opening = editor.hidden;
  editor.hidden = !opening;
  byId("entry-date").setAttribute("aria-expanded", String(opening));
  if (opening) {
    const input = byId("record-date");
    input.max = todayIso();
    input.value = state.selectedDate || todayIso();
    input.focus();
  }
});

byId("record-date").addEventListener("change", () => {
  const value = byId("record-date").value;
  state.selectedDate = value && value !== todayIso() ? value : "";
  updateDateChip();
  closeDateEditor(true);
});

byId("record-date").addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    closeDateEditor(true);
  }
});

const recordButton = byId("record-button");
recordButton.addEventListener("pointerdown", beginPress);
recordButton.addEventListener("pointerup", endPress);
recordButton.addEventListener("pointercancel", endPress);
recordButton.addEventListener("click", (event) => {
  if (event.detail !== 0) return;
  if (recording) {
    stopRecording();
    return;
  }
  if (recordingStarting) return;
  startRecording().then((started) => {
    if (started) setRecordingLatched(true);
  });
});

byId("attach-button").addEventListener("click", () => byId("attachments").click());
byId("attachments").addEventListener("change", () => {
  const input = byId("attachments");
  for (const file of input.files) state.attachments.push(file);
  input.value = "";
  renderAttachments();
});
byId("note-text").addEventListener("input", growNote);
byId("compose-form").addEventListener("submit", submitComposer);

byId("load-more").addEventListener("click", () => load(loaded.nextOffset));
byId("entry-form").addEventListener("submit", saveEntry);
byId("close-dialog").addEventListener("click", () => byId("entry-dialog").close());
byId("retranscribe").addEventListener("click", queueTranscription);
byId("retry").addEventListener("click", retryTranscription);
byId("toggle-private").addEventListener("click", togglePrivate);
byId("delete-entry").addEventListener("click", deleteEntry);
byId("transcript").addEventListener("input", growTranscript);

for (const [key, tabId] of Object.entries(ENTRY_TABS)) {
  byId(tabId).addEventListener("click", () => {
    if (!byId(tabId).disabled) selectEntryPanel(key);
  });
}

byId("add-transcript").addEventListener("click", () => {
  byId("tab-transcript").disabled = false;
  byId("entry-empty").hidden = true;
  selectEntryPanel("transcript");
  byId("transcript").focus();
});

byId("extract-entry").addEventListener("click", async () => {
  if (!state.entry) return;
  const id = state.entry.id;
  try {
    await request(`api/v1/entries/${id}/extract`, { method: "POST" });
    await showExtractions(await request(`api/v1/entries/${id}`));
  } catch (error) {
    setEntryStatus(error.message);
  }
});

byId("handoff-accepted").addEventListener("click", async () => {
  if (!state.entry) return;
  const id = state.entry.id;
  const itemIds = [
    ...byId("extraction-list").querySelectorAll('input[type="checkbox"]'),
  ]
    .filter((box) => box.checked)
    .map((box) => box.value);
  if (!itemIds.length) {
    setEntryStatus("Accept and select at least one item first.");
    return;
  }
  try {
    const result = await request(`api/v1/entries/${id}/handoff`, {
      method: "POST",
      body: JSON.stringify({ item_ids: itemIds }),
    });
    setEntryStatus(`Core run ${result.run_id}: ${result.status}`);
  } catch (error) {
    setEntryStatus(error.message);
  }
});

updateDateChip();
updatePrivateNotice();
refreshHabit();
