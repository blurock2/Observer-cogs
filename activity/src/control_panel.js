const root = document.querySelector("#app");
const esc = (value = "") => String(value).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const guildId = new URLSearchParams(location.search).get("guild_id");
let panel;
let activityData;
let selectedModule = null;
const dirtySettings = new Set();

async function api(url, options = {}) {
  const response = await fetch(url, { credentials: "same-origin", ...options });
  const body = await response.text();
  let data = {};
  try { data = body ? JSON.parse(body) : {}; }
  catch { data = { message: body }; }
  if (!response.ok) {
    const error = new Error(data.error || data.message || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function explainError(error) {
  const raw = String(error?.message || "").trim();
  if (/one-word trigger variations/i.test(raw)) return "Each trigger variation must be a single word. Put phrases on separate lines as individual words, and use no more than 20 variations.";
  if (/one-word triggers/i.test(raw)) return "Add between 1 and 5 triggers. Each trigger must be one word and no longer than 50 characters.";
  if (/already has 30 auto responses/i.test(raw)) return "This server has reached its 30-response limit. Delete a response before adding another.";
  if (/cooldown/i.test(raw)) return "Set the cooldown to a whole number between 0 and 3,600 seconds.";
  if (/responder name/i.test(raw)) return "Enter a responder name between 1 and 50 characters.";
  if (/reply text/i.test(raw)) return "Enter reply text between 1 and 1,800 characters.";
  if (/choose text, embed, or card/i.test(raw)) return "Choose Normal text, Embed, or Card V2 for the response style.";
  if (/auto response not found/i.test(raw)) return "That response could not be found. Refresh the page and try again.";
  if (/not loaded/i.test(raw)) return "Auto Responders are temporarily unavailable. Try again in a moment.";
  if (error?.status === 401 || error?.status === 403) return "Your account does not have permission to make this change. Sign in with the server owner account and try again.";
  if (error?.status >= 500) return "Observer could not complete that request right now. Please try again in a moment.";
  if (error?.status === 400) return "Some of the information was not accepted. Check the fields and try again.";
  if (!error?.status) return "The website could not reach Observer. Check your connection and try again.";
  return "Observer could not complete that request. Please try again.";
}

function showError(error) {
  let notice = document.querySelector("#dashboard-error-toast");
  if (!notice) {
    notice = document.createElement("aside");
    notice.id = "dashboard-error-toast";
    notice.className = "dashboard-error-toast";
    notice.setAttribute("role", "alert");
    notice.setAttribute("aria-live", "assertive");
    document.body.append(notice);
  }
  notice.innerHTML = `<div><strong>We could not complete that</strong><p>${esc(explainError(error))}</p><small>If you are still stuck, <a href="https://discord.gg/tccYb2XSxR" target="_blank" rel="noreferrer">ask in the Observer Support server</a>.</small></div><button type="button" aria-label="Dismiss error">×</button>`;
  notice.querySelector("button").addEventListener("click", () => { notice.hidden = true; });
  notice.hidden = false;
}
function brand() { return `<a class="brand" href="/" aria-label="Observer home"><span class="brand-mark"><img src="/observer.png?v=3" alt=""></span><span>OBSERVER</span></a>`; }

function renderCards() {
  const query = (document.querySelector("#module-search")?.value || "").trim().toLowerCase();
  const modules = panel.modules.filter((item) => `${item.label} ${item.description}`.toLowerCase().includes(query));
  document.querySelector("#module-grid").innerHTML = modules.map((module) => {
    const enabled = module.settings.find((setting) => setting.key === "enabled");
    const state = enabled ? (enabled.value ? "Enabled" : "Disabled") : "Configure options";
    const count = module.key === "auto_responder" ? `${module.responses?.length || 0} RESPONSES` : `${module.settings.length} SETTINGS`;
    return `<article class="control-module" data-open-module="${module.key}" tabindex="0"><div class="module-card-top"><span class="module-count">${count}</span></div><h2>${esc(module.label)}</h2><p>${esc(module.description)}</p><div class="module-card-actions">${enabled ? `<label class="web-toggle"><input type="checkbox" data-toggle-setting="${module.key}|enabled" ${enabled.value ? "checked" : ""}><span></span><b>${state}</b></label>` : `<span class="module-state">${state}</span>`}<button class="configure-module" data-config-module="${module.key}">Configure <span>&#8594;</span></button></div></article>`;
  }).join("") || `<p class="empty-settings">No features match that search.</p>`;
}

function settingHelpText(module, setting) {
  if (setting.description?.trim()) return setting.description.trim();
  const label = setting.label || setting.key.replaceAll("_", " ");
  const moduleName = module.label || "this feature";
  const kindHelp = {
    toggle: "Turn this option on or off. Changes apply immediately.",
    channel: "Choose the Discord channel where this feature should post messages or activity. Observer needs permission to view and send messages there.",
    role: "Choose the Discord role this option applies to. Make sure Observer's role is high enough to assign it when required.",
    integer: "Enter a whole-number value. Check the unit in the option name; values that are too high or too low may affect how often this feature runs.",
    text: "Enter the text or value Observer should use for this option. Save your changes to apply them.",
    ticket_panel: "Customize the ticket panel's wording and available reasons. Save the panel settings before sending the panel."
  }[setting.kind] || "Configure how this option behaves for this server.";
  return `${label} controls part of ${moduleName.toLowerCase()}. ${kindHelp}`;
}

function controlFor(module, setting) {
  const id = `setting-${module.key}-${setting.key}`;
  const value = setting.value;
  const save = `<button class="save-setting" data-save-setting="${module.key}|${setting.key}">Save this setting</button>`;
  let field;
  if (setting.kind === "toggle") {
    field = `<label class="web-toggle"><input id="${id}" type="checkbox" data-toggle-setting="${module.key}|${setting.key}" ${value ? "checked" : ""}><span></span><b>${value ? "On" : "Off"}</b></label><small class="setting-timing">Changes apply immediately</small>`;
  } else if (setting.kind === "channel" || setting.kind === "role") {
    const isChannel = setting.kind === "channel";
    const options = isChannel ? panel.channels : panel.roles;
    const chosen = value == null ? "" : String(value).replace(/\D/g, "");
    const displayOption = (option) => {
      const prefix = isChannel && option.type !== "category" ? "#" : "";
      const kind = isChannel ? option.type.replaceAll("_", " ") : (option.is_default ? "default role" : "role");
      return `${prefix}${option.name} · ${kind}`;
    };
    const selected = options.find((option) => String(option.id) === chosen);
    const optionHtml = options.map((option) => `<option value="${esc(displayOption(option))}" data-id="${esc(option.id)}"></option>`).join("");
    const inputValue = selected ? displayOption(selected) : (chosen ? `Unavailable ${isChannel ? "channel" : "role"} (${chosen})` : "Not set");
    field = `<div class="searchable-picker"><input id="${id}" type="search" list="${id}-options" data-picker-input autocomplete="off" placeholder="Type to search ${isChannel ? "channels" : "roles"}&#8230;" value="${esc(inputValue)}"><datalist id="${id}-options"><option value="Not set" data-id=""></option>${optionHtml}</datalist><input type="hidden" data-setting-value="${module.key}|${setting.key}" value="${esc(chosen)}">${save}</div>`;
  } else if (setting.kind === "ticket_panel") {
    const panelSettings = value || {};
    field = `<div class="ticket-panel-fields"><label>Panel title<input id="${id}" data-ticket-field="panel_title" maxlength="256" value="${esc(panelSettings.panel_title || "")}"></label><label>Panel description<textarea data-ticket-field="panel_description" maxlength="2048">${esc(panelSettings.panel_description || "")}</textarea></label><label>Panel footer<textarea data-ticket-field="panel_footer" maxlength="2048">${esc(panelSettings.panel_footer || "")}</textarea></label><label>Ticket reasons <small>One per line; up to 24.</small><textarea data-ticket-field="reason_options">${esc((panelSettings.reason_options || []).join("\n"))}</textarea></label><div class="ticket-panel-actions"><button class="save-setting" data-save-ticket="${module.key}|${setting.key}">Save panel settings</button><button class="save-setting" data-send-ticket-panel="${module.key}|${setting.key}">Save &amp; send panel to channel</button></div></div>`;
  } else if (module.key === "verification" && setting.key === "message") {
    const text = value == null ? "" : String(value);
    field = `<div class="setting-control verification-message-control"><textarea id="${id}" maxlength="2000" data-setting-value="verification|message">${esc(text)}</textarea><div class="verification-message-actions">${save}<button class="save-setting" type="button" data-send-verification-panel>Save &amp; send verification message</button></div></div><small class="setting-timing">Save the text, then send it with the Verify button to the selected verification channel.</small>`;
  } else {
    const text = value == null ? "" : String(value);
    const input = module.key === "welcomer" && setting.key === "gif_url"
      ? `<input id="${id}" type="url" maxlength="4000" data-setting-value="${module.key}|${setting.key}" data-gif-url-check placeholder="https://media.tenor.com/.../tenor.gif" value="${esc(text)}">`
      : setting.kind === "integer"
      ? `<input id="${id}" type="number" min="0" max="1000000" step="1" data-setting-value="${module.key}|${setting.key}" value="${esc(text)}">`
      : (/message|description|filter/i.test(setting.key) || text.length > 120
        ? `<textarea id="${id}" maxlength="4000" data-setting-value="${module.key}|${setting.key}">${esc(text)}</textarea>`
        : `<input id="${id}" type="text" maxlength="4000" data-setting-value="${module.key}|${setting.key}" value="${esc(text)}">`);
    field = module.key === "welcomer" && setting.key === "gif_url"
      ? `<div class="setting-control">${input}${save}</div><small class="setting-timing gif-check-status" data-gif-check-status role="status" aria-live="polite">Add a GIF link to check whether the image loads.</small>`
      : `<div class="setting-control">${input}${save}</div><small class="setting-timing">Save this setting to apply your changes</small>`;
  }
  const warning = /experimental|permanently|ban automatically/i.test(`${setting.label} ${setting.description}`) ? " setting-warning" : "";
  const help = settingHelpText(module, setting);
  return `<section class="setting-row${warning}"><div class="setting-copy"><div class="setting-label-line"><label for="${id}">${esc(setting.label)}</label><span class="setting-help-wrap"><button class="setting-help" type="button" aria-label="Help: ${esc(setting.label)}" aria-describedby="${id}-help">?</button><span class="setting-help-popout" id="${id}-help" role="tooltip">${esc(help)}</span></span></div>${setting.description ? `<small>${esc(setting.description)}</small>` : ""}</div><div class="setting-widget">${field}</div></section>`;
}

function checkWelcomeGif(input) {
  const status = input.closest(".setting-widget")?.querySelector("[data-gif-check-status]");
  if (!status) return;

  const sequence = (Number(input.dataset.gifCheckSequence) || 0) + 1;
  input.dataset.gifCheckSequence = String(sequence);
  clearTimeout(input.gifCheckTimer);
  const url = input.value.trim();
  status.classList.remove("gif-check-success", "gif-check-warning");

  if (!url) {
    status.textContent = "Add a GIF link to check whether the image loads.";
    return;
  }

  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    status.classList.add("gif-check-warning");
    status.textContent = "This link could not be checked and may not load in the welcome embed.";
    return;
  }
  const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
  const allowedHosts = ["tenor.com", "klipy.com", "giphy.com"];
  const approvedHost = allowedHosts.some((domain) => host === domain || host.endsWith(`.${domain}`));
  if (parsed.protocol !== "https:" || !approvedHost) {
    status.classList.add("gif-check-warning");
    status.textContent = "Use an HTTPS GIF link from Tenor, Klipy, or Giphy. This link may not load.";
    return;
  }

  status.textContent = "Finding and checking the GIF image…";
  input.gifCheckTimer = setTimeout(async () => {
    let imageUrl;
    try {
      const result = await api(`/api/control-panel/${encodeURIComponent(guildId)}/gif-check`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      imageUrl = result.image_url;
    } catch {
      imageUrl = null;
    }
    if (Number(input.dataset.gifCheckSequence) !== sequence) return;
    if (!imageUrl) {
      status.classList.add("gif-check-warning");
      status.textContent = "Could not find a direct GIF image for this link. It may not appear in the welcome embed.";
      return;
    }

    const image = new Image();
    image.referrerPolicy = "no-referrer";
    const finish = (loaded) => {
      if (Number(input.dataset.gifCheckSequence) !== sequence) return;
      clearTimeout(input.gifCheckTimer);
      status.classList.toggle("gif-check-success", loaded);
      status.classList.toggle("gif-check-warning", !loaded);
      status.textContent = loaded
        ? "Image loaded in your browser. Discord may still display it differently."
        : "Could not load this image here. It may not appear in the welcome embed.";
    };
    input.gifCheckTimer = setTimeout(() => finish(false), 8000);
    image.onload = () => finish(image.naturalWidth > 0 && image.naturalHeight > 0);
    image.onerror = () => finish(false);
    image.src = imageUrl;
  }, 400);
}

function autoResponseEditor(module) {
  const responses = module.responses || [];
  const rows = responses.map((response) => `<article class="auto-response-row"><div><strong>${esc(response.responder_name)}</strong><small>Triggers: ${esc((response.triggers || "").split("\n").join(", "))} &#183; ${esc(response.style)} &#183; ${Number(response.cooldown_seconds)}s cooldown</small></div><div><button class="save-setting" type="button" data-edit-response="${esc(response.id)}">Edit</button><button class="save-setting response-delete" type="button" data-delete-response="${esc(response.id)}">Delete</button></div></article>`).join("");
  return `<div class="auto-responder-editor"><div class="auto-responder-list-head"><div><h3>Saved responses</h3><p>${responses.length}/30 responses. A response sends when two or more distinct triggers or variations match one message.</p></div><button class="save-setting" type="button" data-new-response>New response</button></div><div class="auto-response-list">${rows || `<p class="empty-settings">No auto responses configured yet.</p>`}</div><form id="auto-response-form" class="auto-response-form"><input type="hidden" name="id"><h3 id="auto-response-form-title">Create auto response</h3><label>Responder name<input name="responder_name" maxlength="50" required placeholder="e.g. Greeting"></label><label>Triggers <small>1&#8211;5 words, one per line</small><textarea name="triggers" rows="3" required placeholder="hi&#10;hello"></textarea></label><label>Trigger variations <small>Up to 20 one-word variations, one per line</small><textarea name="sub_triggers" rows="3" placeholder="hiya&#10;hey"></textarea></label><label>Response text<textarea name="reply" rows="4" maxlength="1800" required placeholder="Write the response&#8230;"></textarea></label><div class="auto-response-form-grid"><label>Style<select name="style"><option value="text">Normal text</option><option value="embed">Embed</option><option value="card">Card V2</option></select></label><label>Cooldown in seconds<input name="cooldown_seconds" type="number" min="0" max="3600" step="1" value="0" required></label></div><div class="auto-response-form-actions"><button class="save-setting" type="submit">Save response</button><button class="save-setting" type="button" data-cancel-response hidden>Cancel edit</button></div></form></div>`;
}

function renderEditor(key, animate = true, force = false) {
  if (selectedModule === key && !force) return;
  if (selectedModule && selectedModule !== key && [...dirtySettings].some((item) => item.startsWith(`${selectedModule}|`))) {
    if (!confirm("You have unsaved settings. Discard them and open another feature?")) return;
    for (const item of [...dirtySettings]) if (item.startsWith(`${selectedModule}|`)) dirtySettings.delete(item);
  }

  const module = panel.modules.find((item) => item.key === key);
  const editor = document.querySelector("#module-editor");
  if (!module || !editor) return;

  // Build the complete dialog before showing the overlay. If a setting contains
  // malformed data, the existing page remains interactive instead of trapping
  // the user behind an empty modal.
  let markup;
  try {
    const enabled = module.settings?.find((setting) => setting.key === "enabled");
    if (module.key === "auto_responder") {
      markup = `<div class="module-editor-dialog" role="dialog" aria-modal="true" aria-labelledby="module-editor-title"><div class="editor-head"><div><div class="eyebrow">CONFIGURE FEATURE</div><h2 id="module-editor-title">${esc(module.label)}</h2><p>${esc(module.description)}</p></div><button id="close-module-editor" class="editor-close" aria-label="Close settings">&#215;</button></div>${autoResponseEditor(module)}</div>`;
    } else {
      markup = `<div class="module-editor-dialog" role="dialog" aria-modal="true" aria-labelledby="module-editor-title"><div class="editor-head"><div><div class="eyebrow">CONFIGURE FEATURE</div><h2 id="module-editor-title">${esc(module.label)}</h2><p>${esc(module.description)}</p></div><button id="close-module-editor" class="editor-close" aria-label="Close settings">&#215;</button></div>${module.key === "bot" ? `<a class="embed-tool-link" href="/embeds?guild_id=${encodeURIComponent(guildId)}">Open custom embed sender <span>&#8599;</span></a>` : ""}<div class="editor-enable">${enabled ? `<div class="editor-enable-label"><span>${esc(enabled.label)}</span><span class="setting-help-wrap"><button class="setting-help" type="button" aria-label="Help: ${esc(enabled.label)}" aria-describedby="module-${module.key}-enabled-help">?</button><span class="setting-help-popout" id="module-${module.key}-enabled-help" role="tooltip">Turn this feature on or off for this server. When disabled, Observer will stop running this feature here. Other settings are kept so you can enable it again later.</span></span></div><label class="web-toggle"><input type="checkbox" data-toggle-setting="${module.key}|enabled" ${enabled.value ? "checked" : ""}><span></span><b>${enabled.value ? "Enabled" : "Disabled"}</b></label>` : `<span>This feature has no master switch. Configure its options below.</span>`}</div><div class="pending-save-bar"><span>Unsaved edits stay here until you save them.</span><button class="save-setting" data-save-all disabled>Save changes</button></div><div class="settings-list">${(module.settings || []).map((setting) => controlFor(module, setting)).join("") || `<p class="empty-settings">No web settings are defined for this feature yet.</p>`}</div></div>`;
    }
  } catch (error) {
    console.error("Could not render configuration editor:", error);
    showError(new Error("These settings could not be displayed. Refresh the page and try again."));
    return;
  }

  selectedModule = key;
  editor.innerHTML = markup;
  editor.querySelectorAll("[data-gif-url-check]").forEach(checkWelcomeGif);
  // Activate the dialog synchronously. Deferring visibility to requestAnimationFrame
  // while locking body scrolling can leave the whole dashboard unusable if the
  // animation frame is delayed or throttled.
  editor.hidden = false;
  editor.classList.add("is-open");
  document.body.classList.add("modal-open");
}

function closeEditor() {
  const editor = document.querySelector("#module-editor");
  if (!editor || editor.hidden) return;
  if ([...dirtySettings].some((key) => key.startsWith(`${selectedModule}|`)) && !confirm("You have unsaved settings. Close and discard these changes?")) return;
  for (const key of [...dirtySettings]) if (key.startsWith(`${selectedModule}|`)) dirtySettings.delete(key);
  editor.classList.remove("is-open");
  document.body.classList.remove("modal-open");
  selectedModule = null;
  setTimeout(() => { if (!editor.classList.contains("is-open")) editor.hidden = true; }, 240);
}

function activityPanel() {
  if (activityData?.error) {
    return `<aside class="control-activity-panel"><div class="activity-panel-head"><div class="eyebrow">SERVER ACTIVITY</div><h2>Recent reports &amp; actions</h2></div><p class="activity-panel-error">${esc(activityData.error)}</p><a class="activity-panel-link" href="/moderate?guild_id=${encodeURIComponent(guildId)}">Open moderation page &#8599;</a></aside>`;
  }
  const reports = activityData?.reports || [];
  const actions = activityData?.recent_actions || [];
  const reportRows = reports.slice(0, 4).map((report) => {
    const time = new Date(report.created_at);
    return `<a class="activity-entry" href="${esc(report.url)}" target="_blank" rel="noreferrer"><span class="activity-entry-top"><b>Report &#183; ${esc(report.target_name)}</b><i class="activity-status ${report.status === "closed" ? "is-closed" : report.status === "claimed" ? "is-claimed" : ""}">${report.status.toUpperCase()}</i></span><span class="activity-entry-summary">${esc(report.reason || "No reason provided")}</span><small>${Number.isNaN(time.getTime()) ? "Recent" : esc(time.toLocaleString())}</small></a>`;
  }).join("");
  const actionRows = actions.slice(0, 5).map((action) => {
    const time = new Date(action.created_at);
    return `<div class="activity-entry activity-action-entry"><span class="activity-entry-top"><b>${esc(action.case_type)} &#183; ${esc(action.target_name)}</b><i class="activity-case-number">#${esc(action.case_number)}</i></span><span class="activity-entry-summary">${esc(action.reason)}</span><small>${esc(action.moderator_name)} &#183; ${Number.isNaN(time.getTime()) ? "Recent" : esc(time.toLocaleString())}</small></div>`;
  }).join("");
  return `<aside class="control-activity-panel"><div class="activity-panel-head"><div><div class="eyebrow">SERVER ACTIVITY</div><h2>Recent reports &amp; actions</h2></div><a class="activity-panel-link" href="/moderate?guild_id=${encodeURIComponent(guildId)}">View moderation page &#8599;</a></div><section class="activity-panel-section"><h3>Reports</h3>${reportRows || `<p class="activity-panel-empty">${activityData?.reports_configured ? "No reports found in the configured channel." : "No reports channel configured."}</p>`}</section><section class="activity-panel-section"><h3>Moderation actions</h3>${actionRows || `<p class="activity-panel-empty">No moderation actions recorded yet.</p>`}</section></aside>`;
}

async function save(moduleKey, key, value) {
  const isStickyRoleSlot = moduleKey === "sticky_roles" && /^role_\d+$/.test(key);
  const result = await api(`/api/control-panel/${encodeURIComponent(guildId)}/setting`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ module: moduleKey, key, value }) });
  const module = panel.modules.find((item) => item.key === moduleKey);
  const setting = module?.settings.find((item) => item.key === key);
  if (moduleKey === "moderation" && /^punishment_role_\d+$/.test(key)) {
    try {
      // The API returns configured role slots plus the next empty slot, so
      // saving a role reveals the next "add another" selector immediately.
      panel = await api(`/api/control-panel/${encodeURIComponent(guildId)}`);
    } catch (error) {
      if (setting) setting.value = value;
      console.warn("Could not refresh punishment role slots", error);
    }
  } else if (isStickyRoleSlot) {
    setting.value = result.value;
    const slot = Number(key.slice("role_".length));
    if (setting.value != null && slot < 8 && !module.settings.some((item) => item.key === `role_${slot + 1}`)) {
      const next = { ...setting, key: `role_${slot + 1}`, label: `Sticky role ${slot + 1}`, default: null, value: null };
      module.settings.push(next);
      document.querySelector(".settings-list")?.insertAdjacentHTML("beforeend", controlFor(module, next));
    }
    const highestFilled = module.settings.reduce((highest, item) => {
      const number = Number(item.key.slice("role_".length));
      const field = document.querySelector(`[data-setting-value="${moduleKey}|${item.key}"]`);
      const otherDraft = item.key !== key && dirtySettings.has(`${moduleKey}|${item.key}`);
      return item.value != null || field?.value || otherDraft
        ? Math.max(highest, number)
        : highest;
    }, 0);
    const lastVisible = Math.min(8, highestFilled + 1);
    module.settings = module.settings.filter((item) => {
      const number = Number(item.key.slice("role_".length));
      if (number <= lastVisible) return true;
      document.querySelector(`[data-setting-value="${moduleKey}|${item.key}"]`)?.closest(".setting-row")?.remove();
      dirtySettings.delete(`${moduleKey}|${item.key}`);
      return false;
    });
  } else if (setting) {
    setting.value = result.value ?? value;
    if (moduleKey === "welcomer" && key === "gif_url") {
      const input = document.querySelector('[data-gif-url-check]');
      if (input) {
        input.value = String(setting.value || "");
        checkWelcomeGif(input);
      }
    }
  }
  dirtySettings.delete(`${moduleKey}|${key}`);
  renderCards();
  document.querySelectorAll("[data-save-all]").forEach((button) => { button.disabled = ![...dirtySettings].some((item) => item.startsWith(`${selectedModule}|`)); });
  const notice = document.querySelector("#save-notice");
  notice.textContent = "Saved to Observer";
  notice.classList.add("is-visible");
  setTimeout(() => notice.classList.remove("is-visible"), 2200);
}

function render() {
  const guild = panel.guild;
  root.innerHTML = `<div class="dashboard-shell"><nav class="topbar">${brand()}<div class="topnav"><span class="signed-in-label">CONTROL PANEL</span><button class="signout-button" id="signout">Sign out</button></div></nav><main class="control-panel"><a class="back-link" href="/?dashboard=1">&#8592; All servers</a><header class="control-header">${guild.icon ? `<img src="https://cdn.discordapp.com/icons/${encodeURIComponent(guild.id)}/${encodeURIComponent(guild.icon)}.png?size=96" alt="">` : `<span class="control-server-fallback">${esc(guild.name.slice(0, 1).toUpperCase())}</span>`}<div><div class="eyebrow">OBSERVER CONTROL PANEL</div><h1>${esc(guild.name)}</h1><p>Browse and configure features for this server.</p></div></header><div class="control-content-layout"><section class="control-feature-area"><a class="custom-embed-launch-card" href="/embeds?guild_id=${encodeURIComponent(guild.id)}"><span class="custom-embed-launch-copy"><span class="eyebrow">SERVER TOOLS</span><strong>Custom message sender</strong><small>Create an embed (a rich Discord message with a title, text, and image) or a clean card (a simple layout with text and optional buttons).</small></span><span class="custom-embed-launch-arrow" aria-hidden="true">&#8599;</span></a><section class="getting-started"><div><div class="eyebrow">FIRST TIME HERE?</div><h2>Get started</h2><p>Follow these steps to set up Observer for your server.</p></div><ol><li><button data-setup-module="report_msg" data-setup-setting="staff_role">Select a staff role</button></li><li><button data-setup-module="report_msg" data-setup-setting="report_channel">Choose a reports channel</button></li><li><button data-setup-module="security" data-setup-setting="enabled">Review and enable the protections you want</button></li><li><button data-setup-module="report_msg" data-setup-setting="report_channel">Check permissions for the reports channel</button><small>Observer needs permission to view and send messages in that channel.</small></li></ol></section><div class="control-toolbar"><div><h2>Features</h2><p>${panel.modules.length} features and feature groups</p></div><input id="module-search" type="search" placeholder="Search features&#8230;" autocomplete="off"></div><div id="module-grid" class="module-grid"></div><section id="module-editor" class="module-editor" hidden></section><div id="save-notice" class="save-notice" role="status"></div></section>${activityPanel()}</div></main></div>`;
  renderCards();
  document.querySelector("#module-search").addEventListener("input", renderCards);
  document.querySelector("#signout").addEventListener("click", async () => { await api("/auth/logout", { method: "POST" }); location.assign("/"); });
  root.addEventListener("click", async (event) => {
    const card = event.target.closest("[data-open-module]");
    if (card && !event.target.closest("button, input, label, a, textarea, select")) { renderEditor(card.dataset.openModule); return; }
    const setup = event.target.closest("[data-setup-module]");
    if (setup) {
      renderEditor(setup.dataset.setupModule);
      const setting = setup.dataset.setupSetting;
      if (setting) {
        setTimeout(() => {
          const settingValue = `${setup.dataset.setupModule}|${setting}`;
          const storedField = [...document.querySelectorAll("[data-setting-value]")].find((field) => field.dataset.settingValue === settingValue);
          const field = storedField?.type === "hidden"
            ? storedField.closest(".searchable-picker")?.querySelector("[data-picker-input]")
            : storedField;
          field?.scrollIntoView({ behavior: "smooth", block: "center", inline: "nearest" });
          field?.focus({ preventScroll: true });
        }, 280);
      }
      return;
    }
    const config = event.target.closest("[data-config-module]");
    if (config) { renderEditor(config.dataset.configModule); return; }
    if (event.target.closest("[data-new-response]")) {
      const form = document.querySelector("#auto-response-form");
      form.reset();
      form.elements.namedItem("id").value = "";
      document.querySelector("#auto-response-form-title").textContent = "Create auto response";
      document.querySelector("[data-cancel-response]").hidden = true;
      form.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    const editResponse = event.target.closest("[data-edit-response]");
    if (editResponse) {
      const response = panel.modules.find((item) => item.key === "auto_responder")?.responses?.find((item) => String(item.id) === editResponse.dataset.editResponse);
      if (!response) return;
      const form = document.querySelector("#auto-response-form");
      form.elements.namedItem("id").value = response.id;
      form.elements.namedItem("responder_name").value = response.responder_name;
      form.elements.namedItem("triggers").value = response.triggers;
      form.elements.namedItem("sub_triggers").value = response.sub_triggers;
      form.elements.namedItem("reply").value = response.reply;
      form.elements.namedItem("style").value = response.style;
      form.elements.namedItem("cooldown_seconds").value = response.cooldown_seconds;
      document.querySelector("#auto-response-form-title").textContent = `Edit ${response.responder_name}`;
      document.querySelector("[data-cancel-response]").hidden = false;
      form.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    if (event.target.closest("[data-cancel-response]")) {
      const form = document.querySelector("#auto-response-form");
      form.reset();
      form.elements.namedItem("id").value = "";
      document.querySelector("#auto-response-form-title").textContent = "Create auto response";
      document.querySelector("[data-cancel-response]").hidden = true;
      return;
    }
    const deleteResponse = event.target.closest("[data-delete-response]");
    if (deleteResponse) {
      if (!confirm("Delete this auto response?")) return;
      try {
        const result = await api(`/api/control-panel/${encodeURIComponent(guildId)}/auto-responses/${encodeURIComponent(deleteResponse.dataset.deleteResponse)}`, { method: "DELETE" });
        panel.modules.find((item) => item.key === "auto_responder").responses = result.responses;
        renderCards();
        renderEditor("auto_responder", false, true);
      } catch (error) { showError(error); }
      return;
    }
    if (event.target.closest("#close-module-editor") || event.target.id === "module-editor") { closeEditor(); return; }
    if (event.target.closest("[data-save-all]")) {
      const pending = [...dirtySettings].filter((item) => item.startsWith(`${selectedModule}|`));
      for (const item of pending) {
        const [moduleKey, key] = item.split("|");
        const setting = panel.modules.find((entry) => entry.key === moduleKey)?.settings.find((entry) => entry.key === key);
        if (setting?.kind === "ticket_panel") {
          try { await save(moduleKey, key, readTicketPanelFields()); } catch (error) { showError(error); break; }
          continue;
        }
        const input = document.querySelector(`[data-setting-value="${moduleKey}|${key}"]`);
        const pickerSave = document.querySelector(`[data-save-setting="${moduleKey}|${key}"]`);
        if (!setting || !input) continue;
        if (pickerSave?.disabled) { alert("Choose a valid role or channel before saving."); break; }
        const value = setting.kind === "integer" ? Number(input.value) : input.value;
        try { await save(moduleKey, key, value); } catch (error) { showError(error); break; }
      }
      return;
    }
    const saveButton = event.target.closest("[data-save-setting]");
    if (saveButton) {
      const [moduleKey, key] = saveButton.dataset.saveSetting.split("|");
      const input = document.querySelector(`[data-setting-value="${moduleKey}|${key}"]`);
      const setting = panel.modules.find((item) => item.key === moduleKey).settings.find((item) => item.key === key);
      const value = setting.kind === "integer" ? Number(input.value) : input.value;
      saveButton.disabled = true;
      try { await save(moduleKey, key, value); } catch (error) { showError(error); saveButton.disabled = false; }
      return;
    }
    const ticket = event.target.closest("[data-save-ticket]");
    if (ticket) {
      const [moduleKey, key] = ticket.dataset.saveTicket.split("|");
      const value = readTicketPanelFields();
      try { await save(moduleKey, key, value); } catch (error) { showError(error); }
      return;
    }
    const sendVerificationPanel = event.target.closest("[data-send-verification-panel]");
    if (sendVerificationPanel) {
      const messageField = document.querySelector('[data-setting-value="verification|message"]');
      if (!messageField) return;
      sendVerificationPanel.disabled = true;
      try {
        await save("verification", "message", messageField.value);
        const result = await api(`/api/control-panel/${encodeURIComponent(guildId)}/verification-panel`, { method: "POST" });
        const notice = document.querySelector("#save-notice");
        notice.textContent = `Verification message sent to #${result.channel_name}`;
        notice.classList.add("is-visible");
        setTimeout(() => notice.classList.remove("is-visible"), 2600);
      } catch (error) {
        showError(error);
      } finally {
        const currentButton = document.querySelector("[data-send-verification-panel]");
        if (currentButton) currentButton.disabled = false;
      }
      return;
    }
    const sendTicketPanel = event.target.closest("[data-send-ticket-panel]");
    if (sendTicketPanel) {
      const [moduleKey, key] = sendTicketPanel.dataset.sendTicketPanel.split("|");
      sendTicketPanel.disabled = true;
      try {
        await save(moduleKey, key, readTicketPanelFields());
        const result = await api(`/api/control-panel/${encodeURIComponent(guildId)}/ticket-panel`, { method: "POST" });
        const notice = document.querySelector("#save-notice");
        notice.textContent = `Ticket panel sent to #${result.channel_name}`;
        notice.classList.add("is-visible");
        setTimeout(() => notice.classList.remove("is-visible"), 2600);
      } catch (error) {
        showError(error);
      } finally {
        const currentButton = document.querySelector("[data-send-ticket-panel]");
        if (currentButton) currentButton.disabled = false;
      }
    }
  });
  root.addEventListener("submit", async (event) => {
    const form = event.target.closest("#auto-response-form");
    if (!form) return;
    event.preventDefault();
    const lines = (value) => value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
    const payload = {
      responder_name: form.elements.namedItem("responder_name").value.trim(),
      triggers: lines(form.elements.namedItem("triggers").value),
      sub_triggers: lines(form.elements.namedItem("sub_triggers").value),
      reply: form.elements.namedItem("reply").value.trim(),
      style: form.elements.namedItem("style").value,
      cooldown_seconds: Number(form.elements.namedItem("cooldown_seconds").value),
    };
    const id = form.elements.namedItem("id").value;
    if (id) payload.id = Number(id);
    const button = form.querySelector('[type="submit"]');
    button.disabled = true;
    try {
      const result = await api(`/api/control-panel/${encodeURIComponent(guildId)}/auto-responses`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
      panel.modules.find((item) => item.key === "auto_responder").responses = result.responses;
      renderCards();
      renderEditor("auto_responder", false, true);
      const current = document.querySelector("#auto-response-form");
      current.reset();
      current.elements.namedItem("id").value = "";
      document.querySelector("#auto-response-form-title").textContent = "Create auto response";
      document.querySelector("[data-cancel-response]").hidden = true;
    } catch (error) { showError(error); }
    finally { const currentButton = document.querySelector('#auto-response-form [type="submit"]'); if (currentButton) currentButton.disabled = false; }
  });
  root.addEventListener("change", async (event) => {
    const toggle = event.target.closest("[data-toggle-setting]");
    if (toggle) {
      const [moduleKey, key] = toggle.dataset.toggleSetting.split("|");
      toggle.disabled = true;
      try { await save(moduleKey, key, toggle.checked); } catch (error) { toggle.checked = !toggle.checked; showError(error); toggle.disabled = false; }
      const label = toggle.closest(".web-toggle")?.querySelector("b");
      if (label) label.textContent = key === "enabled" ? (toggle.checked ? "Enabled" : "Disabled") : (toggle.checked ? "On" : "Off");
      return;
    }
    const picker = event.target.closest("[data-picker-input]");
    if (picker) {
      syncPicker(picker);
      const saveButton = picker.closest(".searchable-picker")?.querySelector("[data-save-setting]");
      if (saveButton) { const [moduleKey, key] = saveButton.dataset.saveSetting.split("|"); dirtySettings.add(`${moduleKey}|${key}`); document.querySelectorAll("[data-save-all]").forEach((button) => { button.disabled = false; }); }
    }
  });
  root.addEventListener("input", (event) => {
    const settingField = event.target.closest("[data-setting-value]");
    if (settingField) {
      const [moduleKey, key] = settingField.dataset.settingValue.split("|");
      dirtySettings.add(`${moduleKey}|${key}`);
      document.querySelectorAll("[data-save-all]").forEach((button) => { button.disabled = false; });
    }
    const gifField = event.target.closest("[data-gif-url-check]");
    if (gifField) checkWelcomeGif(gifField);
    const ticketField = event.target.closest("[data-ticket-field]");
    if (ticketField) {
      const ticket = ticketField.closest(".ticket-panel-fields")?.querySelector("[data-save-ticket]")?.dataset.saveTicket;
      if (ticket) { dirtySettings.add(ticket); document.querySelectorAll("[data-save-all]").forEach((button) => { button.disabled = false; }); }
    }
    const picker = event.target.closest("[data-picker-input]");
    if (picker) {
      syncPicker(picker);
      const saveButton = picker.closest(".searchable-picker")?.querySelector("[data-save-setting]");
      if (saveButton) { const [moduleKey, key] = saveButton.dataset.saveSetting.split("|"); dirtySettings.add(`${moduleKey}|${key}`); document.querySelectorAll("[data-save-all]").forEach((button) => { button.disabled = false; }); }
    }
  });
  root.addEventListener("keydown", (event) => {
    const card = event.target.closest("[data-open-module]");
    if (card && event.target === card && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      renderEditor(card.dataset.openModule);
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeEditor();
  });
}

function readTicketPanelFields() {
  return {
    panel_title: document.querySelector('[data-ticket-field="panel_title"]').value,
    panel_description: document.querySelector('[data-ticket-field="panel_description"]').value,
    panel_footer: document.querySelector('[data-ticket-field="panel_footer"]').value,
    reason_options: document.querySelector('[data-ticket-field="reason_options"]').value.split("\n").map((item) => item.trim()).filter(Boolean),
  };
}

function syncPicker(input) {
  const wrapper = input.closest(".searchable-picker");
  const options = document.getElementById(input.getAttribute("list"));
  const match = [...(options?.options || [])].find((option) => option.value === input.value);
  const hidden = wrapper.querySelector("[data-setting-value]");
  const saveButton = wrapper.querySelector(".save-setting");
  if (!match) { saveButton.disabled = true; return; }
  hidden.value = match.dataset.id || "";
  saveButton.disabled = false;
}

async function start() {
  try {
    if (!guildId) { location.replace("/"); return; }
    const results = await Promise.allSettled([
      api(`/api/control-panel/${encodeURIComponent(guildId)}`),
      api(`/api/mod-dashboard/${encodeURIComponent(guildId)}`),
    ]);
    if (results[0].status === "rejected") throw results[0].reason;
    panel = results[0].value;
    activityData = results[1].status === "fulfilled" ? results[1].value : { error: results[1].reason.message };
    render();
  } catch (error) {
    root.innerHTML = `<main class="server-error"><div class="error-mark">!</div><h1>Could not load the control panel.</h1><p>${esc(error.message)}</p><a class="back-link" href="/">Return to servers</a></main>`;
  }
}

start();

