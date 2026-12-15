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

function entryButton(entry) {
  const button = element("button", {
    type: "button",
    class: `entry state-${entry.processing_state}`,
  });
  button.append(
    element("span", {
      class: "entry-date",
      text: new Date(entry.recorded_at).toLocaleString(),
    }),
    element("span", { class: "entry-title", text: entry.title }),
    element("span", { class: "entry-state", text: entry.processing_state }),
  );
  if (entry.transcript) {
    button.append(
      element("span", {
        class: "entry-excerpt",
        text: entry.transcript.slice(0, 120),
      }),
    );
  }
  button.addEventListener("click", () => openEntry(entry.id));
  return button;
}

async function load() {
  try {
    const params = new URLSearchParams({ limit: "200" });
    if (state.query) params.set("q", state.query);
    let body;
    if (state.view === "private") {
      if (!state.query) {
        body = await request("api/v1/entries?private=true&limit=200");
      } else {
        body = await request(`api/v1/private/search?${params}`);
      }
    } else {
      body = await request(`api/v1/entries?${params}`);
    }
    const container = byId("view");
    container.replaceChildren();
    if (!body.items.length) {
      container.append(element("p", { class: "empty", text: "Nothing here yet." }));
    }
    for (const entry of body.items) container.append(entryButton(entry));
    setStatus(`${body.total} entr${body.total === 1 ? "y" : "ies"}`);
  } catch (error) {
    setStatus(error.message);
  }
}

function localInputValue(value) {
  if (!value) return "";
  const date = new Date(value);
  const offset = date.getTimezoneOffset() * 60000;
  return new Date(date.getTime() - offset).toISOString().slice(0, 16);
}

async function openEntry(id) {
  const entry = await request(`api/v1/entries/${id}`);
  state.entry = entry;
  byId("entry-title").textContent = "Edit entry";
  byId("entry-id").value = entry.id;
  byId("title").value = entry.title;
  byId("recorded_at").value = localInputValue(entry.recorded_at);
  byId("timezone").value = entry.timezone;
  byId("transcript").value = entry.transcript;
  byId("private").checked = entry.is_private;
  byId("new-entry-only").hidden = true;
  byId("audio-retained").checked = entry.audio_retained;
  const warning = byId("disclosure-warning");
  warning.hidden = !(entry.is_private && entry.last_external_disclosure_at);
  warning.textContent = entry.last_external_disclosure_at
    ? `This entry was processed externally at ${entry.last_external_disclosure_at} before it was made private; that disclosure cannot be retracted.`
    : "";
  byId("entry-dialog").showModal();
  await showRevisions(entry.id);
  await showExtractions(entry);
  const audio = byId("entry-audio");
  if (entry.audio_path) {
    audio.src = `api/v1/entries/${entry.id}/audio`;
    audio.hidden = false;
  } else {
    audio.removeAttribute("src");
    audio.hidden = true;
  }
}

async function showExtractions(entry) {
  const section = byId("extractions");
  const list = byId("extraction-list");
  list.replaceChildren();
  section.hidden = entry.is_private;
  if (entry.is_private) return;
  const body = await request(`api/v1/extractions?entry_id=${entry.id}`);
  for (const item of body.items) {
    const row = element("li", {});
    const checkbox = element("input", {
      type: "checkbox",
      value: item.id,
      "aria-label": `Select ${item.text}`,
    });
    checkbox.checked = item.state === "accepted";
    row.append(
      checkbox,
      element("span", {
        text: ` [${item.state}] ${item.kind}: ${item.text} (source: ${item.source_passage})`,
      }),
    );
    for (const action of ["accept", "reject", "private"]) {
      const button = element("button", { type: "button", text: action });
      button.addEventListener("click", () =>
        transitionItem(entry, item.id, action),
      );
      row.append(button);
    }
    const editButton = element("button", { type: "button", text: "edit" });
    editButton.addEventListener("click", () => {
      const text = window.prompt("New text", item.text);
      if (text) transitionItem(entry, item.id, "edit", { text });
    });
    row.append(editButton);
    list.append(row);
  }
}

async function transitionItem(entry, itemId, action, payload) {
  try {
    await request(`api/v1/extractions/${itemId}/${action}`, {
      method: "POST",
      body: payload ? JSON.stringify(payload) : undefined,
    });
    await showExtractions(entry);
  } catch (error) {
    setStatus(error.message);
  }
}

async function showRevisions(entryId) {
  const body = await request(`api/v1/entries/${entryId}/revisions`);
  const list = byId("revisions");
  list.replaceChildren();
  for (const revision of body.items) {
    list.append(
      element("li", {
        text: `${revision.created_at} (${revision.actor}): ${revision.text.slice(0, 160)}`,
      }),
    );
  }
}

function openNew() {
  state.entry = null;
  byId("entry-title").textContent = "New entry";
  byId("entry-form").reset();
  byId("entry-id").value = "";
  byId("timezone").value = "UTC";
  byId("audio-retained").checked = true;
  byId("new-entry-only").hidden = false;
  byId("disclosure-warning").hidden = true;
  byId("revisions") && byId("revisions").replaceChildren();
  byId("entry-dialog").showModal();
}

async function save(event) {
  event.preventDefault();
  try {
    const id = byId("entry-id").value;
    if (!id) {
      const form = new FormData();
      form.set("title", byId("title").value || "Untitled");
      if (byId("recorded_at").value) {
        form.set("recorded_at", new Date(byId("recorded_at").value).toISOString());
      }
      form.set("timezone", byId("timezone").value || "UTC");
      form.set("private", String(byId("private").checked));
      form.set("audio_retained", String(byId("audio-retained").checked));
      if (byId("transcript").value) form.set("transcript", byId("transcript").value);
      const file = byId("audio").files[0];
      if (file) form.set("audio", file);
      await request("api/v1/entries", { method: "POST", body: form });
    } else {
      await request(`api/v1/entries/${id}`, {
        method: "PATCH",
        body: JSON.stringify({
          title: byId("title").value,
          recorded_at: byId("recorded_at").value
            ? new Date(byId("recorded_at").value).toISOString()
            : undefined,
          timezone: byId("timezone").value || "UTC",
          audio_retained: byId("audio-retained").checked,
        }),
      });
      if (byId("transcript").value !== state.entry.transcript) {
        await request(`api/v1/entries/${id}/transcript`, {
          method: "POST",
          body: JSON.stringify({ text: byId("transcript").value }),
        });
      }
    }
    byId("entry-dialog").close();
    setStatus("Saved.");
    await load();
  } catch (error) {
    setStatus(error.message);
  }
}

async function queueTranscription() {
  try {
    const body = await request(`api/v1/entries/${byId("entry-id").value}/retranscribe`, {
      method: "POST",
    });
    setStatus(`Transcription ${body.state}.`);
    await load();
  } catch (error) {
    setStatus(error.message);
  }
}

async function retryTranscription() {
  try {
    const body = await request(`api/v1/entries/${byId("entry-id").value}/retry`, {
      method: "POST",
    });
    setStatus(`Transcription ${body.state}.`);
    await load();
  } catch (error) {
    setStatus(error.message);
  }
}

async function togglePrivate() {
  try {
    const body = await request(`api/v1/entries/${byId("entry-id").value}/privacy`, {
      method: "POST",
      body: JSON.stringify({ private: !byId("private").checked }),
    });
    byId("private").checked = body.entry.is_private;
    if (body.warning) {
      byId("disclosure-warning").hidden = false;
      byId("disclosure-warning").textContent = body.warning;
    }
    setStatus(body.entry.is_private ? "Moved to the private area." : "Left the private area.");
    await load();
  } catch (error) {
    setStatus(error.message);
  }
}

async function deleteEntry() {
  try {
    await request(`api/v1/entries/${byId("entry-id").value}`, { method: "DELETE" });
    byId("entry-dialog").close();
    setStatus("Entry deleted.");
    await load();
  } catch (error) {
    setStatus(error.message);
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
byId("entry-form").addEventListener("submit", save);
byId("close-dialog").addEventListener("click", () => byId("entry-dialog").close());
byId("close-detail").addEventListener("click", () => byId("detail-dialog").close());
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
    setStatus(error.message);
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
    setStatus("Accept and select at least one item first.");
    return;
  }
  try {
    const result = await request(`api/v1/entries/${id}/handoff`, {
      method: "POST",
      body: JSON.stringify({ item_ids: itemIds }),
    });
    setStatus(`Core run ${result.run_id}: ${result.status}`);
  } catch (error) {
    setStatus(error.message);
  }
});

load();
