"use strict";

(() => {
  const byId = (id) => document.getElementById(id);
  const ui = {
    access: byId("access-section"), accessForm: byId("access-form"), accessKey: byId("access-key"),
    accessButton: byId("access-button"), accessMessage: byId("access-message"), loading: byId("session-loading"),
    workspace: byId("workspace"), logout: byId("logout-button"), connectForm: byId("connect-form"),
    connectButton: byId("connect-button"), connectMessage: byId("connect-message"), another: byId("add-another-button"),
    name: byId("full-name"), email: byId("email"), code: byId("employee-code"), iqama: byId("iqama-id"),
    reveal: byId("toggle-iqama"), people: byId("people-list"), count: byId("people-count"), empty: byId("empty-state"),
    peopleMessage: byId("people-message"), peopleLoading: byId("people-loading"), refresh: byId("refresh-button"),
    modeBanner: byId("mode-banner"), modeLabel: byId("mode-label"), modeDescription: byId("mode-description"),
  };
  const state = { authenticated: false, mode: "dry_run", ready: false, people: [], requestVersion: 0, sessionEpoch: 0 };

  class ApiError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  async function request(path, method = "GET", body) {
    let response;
    const epoch = state.sessionEpoch;
    try {
      response = await fetch(path, {
        method, credentials: "same-origin", cache: "no-store",
        headers: body === undefined ? { Accept: "application/json" } : { Accept: "application/json", "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new ApiError("We couldn’t reach the service. Check your connection and try again.", 0);
    }
    let data;
    try { data = await response.json(); }
    catch { throw new ApiError("The service returned an unexpected response. Please try again.", response.status); }
    if (!data || typeof data !== "object") throw new ApiError("The service returned an unexpected response.", response.status);
    if (!response.ok) {
      if (response.status === 401 && state.authenticated && epoch === state.sessionEpoch) {
        lockWorkspace("Your session has ended. Enter your access key to continue.");
      }
      throw new ApiError(typeof data.message === "string" ? data.message : "The request could not be completed. Please try again.", response.status);
    }
    return data;
  }

  function message(node, text) {
    node.textContent = text || "";
    node.hidden = !text;
  }

  function busy(button, active, text) {
    button.disabled = active;
    button.setAttribute("aria-busy", String(active));
    const label = button.querySelector("span");
    if (text && label) label.textContent = text;
  }

  function hideIqama() {
    ui.iqama.value = "";
    ui.iqama.type = "password";
    ui.reveal.setAttribute("aria-pressed", "false");
    ui.reveal.setAttribute("aria-label", "Show Iqama ID");
  }

  function lockWorkspace(text = "") {
    state.authenticated = false;
    state.people = [];
    state.requestVersion += 1;
    state.sessionEpoch += 1;
    state.ready = false;
    ui.workspace.hidden = true;
    ui.logout.hidden = true;
    ui.access.hidden = false;
    ui.loading.hidden = true;
    ui.people.replaceChildren();
    ui.connectForm.reset();
    ui.accessKey.value = "";
    hideIqama();
    message(ui.connectMessage, "");
    message(ui.peopleMessage, "");
    message(ui.accessMessage, text);
    ui.another.hidden = true;
  }

  function unlockWorkspace() {
    state.authenticated = true;
    state.sessionEpoch += 1;
    ui.access.hidden = true;
    ui.workspace.hidden = false;
    ui.logout.hidden = false;
    ui.loading.hidden = true;
    ui.accessKey.value = "";
    message(ui.accessMessage, "");
  }

  function updateMode(mode, ready, detail) {
    state.mode = ["dry_run", "live", "paused"].includes(mode) ? mode : "dry_run";
    state.ready = ready === true;
    let label; let description; let tone;
    if (!state.ready) {
      label = "Setup needed"; tone = "warning";
      description = detail || "The workspace needs its Jisr connection settings before scheduled punches can run.";
    } else if (state.mode === "paused") {
      label = "Automation paused"; tone = "warning";
      description = "Connected people stay saved. Scheduled punches are paused for everyone.";
    } else if (state.mode === "dry_run") {
      label = "Dry run"; tone = "warning";
      description = "You can verify and connect people. Live attendance punches are not sent while dry run is enabled.";
    } else {
      label = "Live schedule"; tone = "live";
      description = "Connected people are included in the 09:30 AM and 06:00 PM schedule. Friday is always skipped.";
    }
    ui.modeLabel.textContent = label;
    ui.modeDescription.textContent = description;
    ui.modeBanner.dataset.tone = tone;
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function dateLabel(value, includeTime = false) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Riyadh", day: "numeric", month: "short",
      ...(includeTime ? { hour: "2-digit", minute: "2-digit", hour12: true } : {}),
    }).format(date);
  }

  function eventCell(label, event) {
    const cell = element("div");
    cell.append(element("div", "event-label", label));
    const names = {
      accepted: "Queued by Jisr", success: "Processed by Jisr", failed: "Needs attention", error: "Needs attention",
      skipped: "Skipped", reserved: "Outcome pending", dry_run: "Dry run only", duplicate_suppressed: "Earlier attempt exists",
    };
    cell.append(element("p", "event-value", event ? (names[event.status] || "Processing status unknown") : "No punches yet"));
    if (event && event.at) cell.append(element("span", "event-time", dateLabel(event.at, true)));
    return cell;
  }

  function personCard(person) {
    const card = element("article", "person-card");
    const top = element("div", "person-top");
    const initials = String(person.full_name || "").trim().split(/\s+/).filter(Boolean).slice(0, 2).map((word) => Array.from(word)[0]).join("");
    const avatar = element("span", "avatar", initials || "P");
    avatar.setAttribute("aria-hidden", "true");
    const identity = element("div", "person-identity");
    const name = element("h3", "person-name", person.full_name || "Connected person");
    name.dir = "auto";
    identity.append(name, element("p", "person-email", person.email || ""));
    top.append(avatar, identity, element("span", "connected-tag", "Connected"));
    const identifiers = element("div", "person-identifiers");
    const code = element("div", "", "Jisr employee ID");
    code.append(element("strong", "", String(person.employee_code || "")));
    const iqama = element("div", "", "Iqama ID");
    const last4 = String(person.iqama_last4 || "");
    iqama.append(element("strong", "", /^[0-9]{4}$/.test(last4) ? "••••••" + last4 : "Verified"));
    identifiers.append(code, iqama);
    const events = element("div", "person-events");
    events.append(eventCell("Last check in", person.last_check_in), eventCell("Last check out", person.last_check_out));
    const bottom = element("div", "person-bottom");
    const joined = dateLabel(person.connected_at);
    bottom.append(element("span", "connected-date", joined ? "Connected " + joined : "Identity verified"));
    const remove = element("button", "disconnect-button", "Disconnect");
    remove.type = "button";
    remove.setAttribute("aria-label", "Disconnect " + String(person.full_name || "this person"));
    remove.addEventListener("click", () => confirmDisconnect(card, remove, person));
    bottom.append(remove);
    card.append(top, identifiers, events, bottom);
    return card;
  }

  function renderPeople() {
    ui.people.replaceChildren(...state.people.map(personCard));
    ui.count.textContent = String(state.people.length);
    ui.empty.hidden = state.people.length !== 0;
  }

  async function loadPeople() {
    const version = ++state.requestVersion;
    ui.peopleLoading.hidden = false;
    ui.empty.hidden = true;
    ui.refresh.disabled = true;
    message(ui.peopleMessage, "");
    try {
      const data = await request("/api/people");
      if (!state.authenticated || version !== state.requestVersion) return;
      if (!Array.isArray(data.people)) throw new ApiError("The people list could not be read. Please refresh.", 0);
      state.people = data.people;
      updateMode(data.mode, data.ready, data.message);
      renderPeople();
    } catch (error) {
      if (state.authenticated && version === state.requestVersion) message(ui.peopleMessage, error.message);
    } finally {
      if (version === state.requestVersion) {
        ui.peopleLoading.hidden = true;
        ui.refresh.disabled = false;
      }
    }
  }

  function confirmDisconnect(card, trigger, person) {
    if (card.querySelector(".disconnect-confirm")) return;
    trigger.hidden = true;
    const confirm = element("div", "disconnect-confirm");
    confirm.append(element("p", "", "Remove this person from future scheduled punches? Any punch already in progress may still complete."));
    const actions = element("div", "confirm-actions");
    const remove = element("button", "button button-danger", "Disconnect person");
    const cancel = element("button", "button button-quiet", "Keep connected");
    remove.type = "button"; cancel.type = "button";
    const errorMessage = element("p", "form-message");
    errorMessage.hidden = true;
    errorMessage.setAttribute("role", "alert");
    cancel.addEventListener("click", () => { confirm.remove(); trigger.hidden = false; trigger.focus(); });
    remove.addEventListener("click", async () => {
      const epoch = state.sessionEpoch;
      remove.disabled = true; cancel.disabled = true;
      remove.textContent = "Disconnecting…";
      message(errorMessage, "");
      try {
        const data = await request("/api/people", "DELETE", { id: person.id });
        if (!state.authenticated || epoch !== state.sessionEpoch) return;
        if (data.status !== "disconnected") throw new ApiError("The connection was not removed. Please refresh and try again.", 0);
        state.people = state.people.filter((item) => item.id !== person.id);
        renderPeople();
        ui.refresh.focus();
      } catch (error) {
        if (state.authenticated && epoch === state.sessionEpoch) message(errorMessage, error.message);
        remove.disabled = false; cancel.disabled = false;
        remove.textContent = "Disconnect person";
      }
    });
    actions.append(remove, cancel);
    confirm.append(actions, errorMessage);
    card.append(confirm);
    cancel.focus();
  }

  ui.accessForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!ui.accessForm.reportValidity()) return;
    busy(ui.accessButton, true, "Opening workspace…");
    message(ui.accessMessage, "");
    const payload = { access_key: ui.accessKey.value };
    ui.accessKey.value = "";
    try {
      const data = await request("/api/session", "POST", payload);
      if (data.authenticated !== true) throw new ApiError("The session could not be confirmed. Please try again.", 0);
      unlockWorkspace();
      await loadPeople();
      if (state.authenticated) ui.name.focus();
    } catch (error) {
      message(ui.accessMessage, error.message);
      ui.accessKey.focus();
    } finally {
      payload.access_key = "";
      busy(ui.accessButton, false, "Open workspace");
    }
  });

  ui.logout.addEventListener("click", async () => {
    ui.logout.disabled = true;
    try {
      await request("/api/session", "DELETE", {});
      lockWorkspace();
      ui.accessKey.focus();
    } catch (error) {
      if (state.authenticated) message(ui.peopleMessage, "The workspace could not be locked. " + error.message);
    } finally { ui.logout.disabled = false; }
  });

  ui.reveal.addEventListener("click", () => {
    const show = ui.iqama.type === "password";
    ui.iqama.type = show ? "text" : "password";
    ui.reveal.setAttribute("aria-pressed", String(show));
    ui.reveal.setAttribute("aria-label", show ? "Hide Iqama ID" : "Show Iqama ID");
  });

  ui.connectForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    for (const input of [ui.name, ui.email, ui.code, ui.iqama]) input.value = input.value.trim();
    if (!ui.connectForm.reportValidity()) return;
    const epoch = state.sessionEpoch;
    busy(ui.connectButton, true, "Verifying with Jisr…");
    ui.another.hidden = true;
    message(ui.connectMessage, "");
    const payload = { full_name: ui.name.value, email: ui.email.value, employee_code: ui.code.value, iqama_id: ui.iqama.value };
    for (const input of [ui.name, ui.email, ui.code, ui.iqama]) input.disabled = true;
    hideIqama();
    try {
      const data = await request("/api/people", "POST", payload);
      payload.iqama_id = "";
      if (!state.authenticated || epoch !== state.sessionEpoch) return;
      if (!["connected", "already_connected"].includes(data.status) || !data.person || !data.person.id) {
        throw new ApiError("The connection could not be confirmed. Refresh the people list before trying again.", 0);
      }
      const personIndex = state.people.findIndex((person) => person.id === data.person.id);
      if (personIndex < 0) state.people.unshift(data.person);
      else state.people[personIndex] = data.person;
      renderPeople();
      updateMode(data.mode, data.ready, data.message);
      ui.connectMessage.dataset.tone = "success";
      ui.connectMessage.replaceChildren(
        element("strong", "", data.status === "already_connected" ? "Already connected successfully." : "Connected successfully."),
        element("p", "", state.mode === "live" && state.ready
          ? "All details match Jisr. This person is included in the next scheduled attendance runs."
          : "All details match Jisr and this person is saved. Live attendance is not active until automation is ready and live mode is enabled."),
      );
      ui.connectMessage.hidden = false;
      ui.another.hidden = false;
      ui.connectForm.reset();
      await loadPeople();
    } catch (error) {
      if (state.authenticated && epoch === state.sessionEpoch) {
        ui.connectMessage.dataset.tone = "error";
        message(ui.connectMessage, error.message);
      }
    } finally {
      payload.iqama_id = "";
      hideIqama();
      for (const input of [ui.name, ui.email, ui.code, ui.iqama]) input.disabled = false;
      busy(ui.connectButton, false, "Connect to Jisr");
    }
  });

  ui.another.addEventListener("click", () => {
    ui.connectForm.reset();
    hideIqama();
    message(ui.connectMessage, "");
    ui.another.hidden = true;
    ui.name.focus();
  });
  ui.refresh.addEventListener("click", loadPeople);

  async function start() {
    try {
      const data = await request("/api/session");
      if (data.authenticated === true) { unlockWorkspace(); await loadPeople(); }
      else lockWorkspace();
    } catch (error) {
      lockWorkspace(error.status === 401 ? "" : error.message);
    }
  }
  start();
})();
