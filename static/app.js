/* AnotherMe Diary shell. All untrusted text is rendered with textContent, never innerHTML. */
"use strict";

const state = { view: "entries", query: "", entry: null };
const byId = (id) => document.getElementById(id);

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

function growTranscript() {
  const area = byId("transcript");
  if (!area.scrollHeight) return;
  area.style.height = "auto";
  area.style.height = `${area.scrollHeight}px`;
}

function derivedTitle(transcript, recordedAt) {
  const first = transcript.trim().split("\n")[0].trim();
  if (first) return first.slice(0, 300);
  const date = recordedAt ? new Date(recordedAt) : new Date();
  const chosen = Number.isNaN(date.getTime()) ? new Date() : date;
  const pad = (value) => String(value).padStart(2, "0");
  return `${chosen.getFullYear()}-${pad(chosen.getMonth() + 1)}-${pad(chosen.getDate())}`;
}

function entryButton(entry) {
  const button = element("button", {
    type: "button",
    class: `entry state-${entry.processing_state}${entry.is_private ? " is-private" : ""}`,
  });
  const recorded = new Date(entry.recorded_at);
  const meta = element("span", { class: "entry-meta" });
  meta.append(
    element("time", {
      datetime: entry.recorded_at,
      text: recorded.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
    }),
    element("span", { class: "entry-state", text: entry.processing_state }),
  );
  if (entry.is_private) meta.append(element("span", { class: "entry-private", text: "private" }));
  button.append(meta, element("strong", { class: "entry-title", text: entry.title }));
  if (entry.transcript) {
    button.append(
      element("span", {
        class: "entry-excerpt",
        text: entry.transcript.slice(0, 160),
      }),
    );
  }
  button.addEventListener("click", () => openEntry(entry.id));
  return button;
}

const PAGE_SIZE = 50;
let listRequest = 0;
let detailRequest = 0;
const loaded = { items: [], total: 0, nextOffset: 0 };

function renderEntries(items) {
  const container = byId("view");
  container.replaceChildren();
  const groups = new Map();
  for (const entry of items) {
    const day = new Date(entry.recorded_at).toLocaleDateString();
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day).push(entry);
  }
  for (const [day, entries] of groups) {
    container.append(element("h2", { class: "group-heading", text: day }));
    for (const entry of entries) container.append(entryButton(entry));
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
      text: state.query ? "No entries match." : "Nothing here yet.",
    }),
  );
  const cta = element("button", { type: "button", text: "Write an entry" });
  cta.addEventListener("click", openNew);
  empty.append(cta);
  container.append(empty);
}

async function load(offset = 0) {
  const token = ++listRequest;
  const loadMore = byId("load-more");
  const previousLoadMoreHidden = loadMore.hidden;
  const view = byId("view");
  view.setAttribute("aria-busy", "true");
  if (offset === 0) renderLoading();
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
    if (windowOnly) {
      setStatus(mayHaveMore ? `Showing ${loaded.items.length}+` : `Showing ${loaded.items.length}`);
    } else {
      setStatus(`Showing ${loaded.items.length} of ${loaded.total}`);
    }
    byId("load-more").hidden = windowOnly
      ? !mayHaveMore
      : loaded.items.length >= loaded.total;
  } catch (error) {
    if (token === listRequest) {
      setStatus(error.message);
      // A failed refresh must not take the paging control away with it.
      loadMore.hidden = previousLoadMoreHidden;
      if (offset === 0 && !loaded.items.length) byId("view").replaceChildren();
    }
  } finally {
    if (token === listRequest) view.removeAttribute("aria-busy");
  }
}

function localInputValue(value) {
  if (!value) return "";
  const date = new Date(value);
  const offset = date.getTimezoneOffset() * 60000;
  return new Date(date.getTime() - offset).toISOString().slice(0, 16);
}

function showEntryActions(entry) {
  const privacy = byId("toggle-private");
  privacy.hidden = false;
  privacy.textContent = entry.is_private ? "Make public" : "Make private";
  byId("retranscribe").hidden = entry.is_private || !entry.audio_path;
  byId("retry").hidden = entry.is_private || entry.processing_state !== "failed";
  byId("delete-entry").hidden = false;
}

async function openEntry(id) {
  const token = ++detailRequest;
  try {
    const entry = await request(`api/v1/entries/${id}`);
    if (token !== detailRequest) return;
    state.entry = entry;
    byId("entry-title").textContent = "Edit entry";
    byId("entry-id").value = entry.id;
    byId("title").value = entry.title;
    byId("recorded_at").value = localInputValue(entry.recorded_at);
    byId("timezone").value = entry.timezone;
    byId("transcript").value = entry.transcript;
    byId("audio-retained").checked = entry.audio_retained;
    byId("private").checked = entry.is_private;
    byId("private-field").hidden = true;
    byId("audio-field").hidden = true;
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
    } else {
      audio.removeAttribute("src");
      audio.hidden = true;
    }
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
    if (byId("entry-id").value !== entry.id) return;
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
    if (byId("entry-id").value !== entryId) return;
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

function openNew() {
  state.entry = null;
  byId("entry-title").textContent = "New entry";
  byId("entry-form").reset();
  byId("entry-id").value = "";
  byId("timezone").value = "UTC";
  byId("audio-retained").checked = true;
  byId("audio-field").hidden = false;
  byId("private-field").hidden = false;
  byId("entry-details").open = false;
  byId("history").hidden = true;
  byId("revisions").replaceChildren();
  byId("extractions").hidden = true;
  byId("extraction-list").replaceChildren();
  byId("toggle-private").hidden = true;
  byId("retranscribe").hidden = true;
  byId("retry").hidden = true;
  byId("delete-entry").hidden = true;
  byId("disclosure-warning").hidden = true;
  byId("disclosure-warning").textContent = "";
  byId("entry-audio").hidden = true;
  byId("entry-audio").removeAttribute("src");
  setEntryStatus("");
  byId("entry-dialog").showModal();
  growTranscript();
}

async function save(event) {
  event.preventDefault();
  const button = byId("save-entry");
  button.disabled = true;
  button.textContent = "Saving…";
  setEntryStatus("");
  try {
    const id = byId("entry-id").value;
    const transcript = byId("transcript").value;
    const title =
      byId("title").value.trim() || derivedTitle(transcript, byId("recorded_at").value);
    if (!id) {
      const form = new FormData();
      form.set("title", title);
      if (byId("recorded_at").value) {
        form.set("recorded_at", new Date(byId("recorded_at").value).toISOString());
      }
      form.set("timezone", byId("timezone").value || "UTC");
      form.set("private", String(byId("private").checked));
      form.set("audio_retained", String(byId("audio-retained").checked));
      if (transcript) form.set("transcript", transcript);
      const file = byId("audio").files[0];
      if (file) form.set("audio", file);
      await request("api/v1/entries", { method: "POST", body: form });
    } else {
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
    }
    byId("entry-dialog").close();
    setStatus("Saved.");
    await load();
  } catch (error) {
    setEntryStatus(error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Save";
  }
}

async function queueTranscription() {
  try {
    const body = await request(`api/v1/entries/${byId("entry-id").value}/retranscribe`, {
      method: "POST",
    });
    setEntryStatus(`Transcription ${body.state}.`);
    await load();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

async function retryTranscription() {
  try {
    const body = await request(`api/v1/entries/${byId("entry-id").value}/retry`, {
      method: "POST",
    });
    setEntryStatus(`Transcription ${body.state}.`);
    await load();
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
    byId("private").checked = body.entry.is_private;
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
    await load();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

async function deleteEntry() {
  if (!window.confirm("Delete this entry?")) return;
  try {
    await request(`api/v1/entries/${byId("entry-id").value}`, { method: "DELETE" });
    byId("entry-dialog").close();
    setStatus("Entry deleted.");
    await load();
  } catch (error) {
    setEntryStatus(error.message);
  }
}

byId("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  state.query = byId("search").value;
  load();
});
for (const button of document.querySelectorAll("[data-view]")) {
  button.addEventListener("click", () => {
    state.view = button.dataset.view;
    for (const other of document.querySelectorAll("[data-view]")) {
      other.setAttribute("aria-pressed", String(other === button));
    }
    byId("private-notice").hidden = state.view !== "private";
    load();
  });
}
byId("new-entry").addEventListener("click", openNew);
byId("record-entry").addEventListener("click", () => {
  openNew();
  byId("audio").focus();
});
byId("load-more").addEventListener("click", () => load(loaded.nextOffset));
byId("entry-form").addEventListener("submit", save);
byId("transcript").addEventListener("input", growTranscript);
byId("close-dialog").addEventListener("click", () => byId("entry-dialog").close());
byId("retranscribe").addEventListener("click", queueTranscription);
byId("retry").addEventListener("click", retryTranscription);
byId("toggle-private").addEventListener("click", togglePrivate);
byId("delete-entry").addEventListener("click", deleteEntry);
byId("extract-entry").addEventListener("click", async () => {
  const id = byId("entry-id").value;
  try {
    await request(`api/v1/entries/${id}/extract`, { method: "POST" });
    await showExtractions(await request(`api/v1/entries/${id}`));
  } catch (error) {
    setEntryStatus(error.message);
  }
});
byId("handoff-accepted").addEventListener("click", async () => {
  const id = byId("entry-id").value;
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

load();
