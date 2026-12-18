"use strict";

const $ = (id) => document.getElementById(id);

(() => {
  const modal = $("mcp-setup"), client = $("mcp-client"), role = $("mcp-role");
  const snippet = $("mcp-snippet"), next = $("mcp-next"), copy = $("mcp-copy");
  const alert = text => { $("mcp-alert").textContent = text; };
  const hints = {
    "claude-code": "Start Claude Code in the project and open /mcp.",
    codex: "Restart Codex and check the MCP servers in settings or run codex mcp list.",
    gemini: "Start Gemini CLI in the project and open /mcp.",
    cursor: "Reopen the project in Cursor and check Tools & MCP in settings."
  };
  let request = 0;
  function step(verify) {
    $("mcp-config").hidden = verify;
    $("mcp-verify").hidden = !verify;
    next.textContent = verify ? "Back to settings" : "Next · verify connection";
    $("mcp-step").textContent = verify ? "Step 2 of 2" : "Step 1 of 2";
    $("mcp-list").replaceChildren();
    alert("");
  }
  async function preview() {
    const ticket = ++request;
    step(false);
    snippet.value = "";
    copy.disabled = next.disabled = true;
    $("mcp-target").textContent = "Preparing settings…";
    $("mcp-scope").textContent = client.value === "codex" ?
      "User settings apply across projects. Only connect a database you trust." :
      "Use the project root. Adding a file may require fresh evidence on an existing card.";
    $("mcp-hint").textContent = hints[client.value];
    try {
      const data = await api("mcp-setup", {}, {action:"preview", agent:client.value, role:role.value});
      if (ticket !== request) return;
      $("mcp-target").textContent = data.destination + " · " + data.format;
      snippet.value = data.snippet;
      copy.textContent = "Copy " + data.format;
      copy.disabled = next.disabled = false;
    } catch (e) {
      if (ticket === request) { $("mcp-target").textContent = ""; alert(e.message); }
    }
  }
  async function check() {
    const ticket = ++request, host = $("mcp-list");
    host.textContent = "Checking this database…";
    try {
      const rows = await api("mcp-setup", {}, {action:"connections"});
      if (ticket !== request) return;
      const active = rows.filter(r => r.connected);
      host.replaceChildren(node("strong", active.length ? "Active MCP servers for this database" :
        "No active connection. Check the file location, restart the client and retry."));
      if (active.length) host.append(node("p", "Match the reported client name and role. Other sessions can appear here."));
      for (const row of [...active, ...rows.filter(r => !r.connected).slice(0, 3)]) {
        host.append(node("p", [row.connected ? "Active" : "Previous", row.client, row.role, row.last_seen].join(" · ")));
      }
    } catch (e) { if (ticket === request) host.textContent = e.message; }
  }
  $("mcp-open").onclick = () => { modal.showModal(); preview(); };
  client.onchange = role.onchange = preview;
  modal.onclose = () => { request++; snippet.value = ""; };
  copy.onclick = async () => {
    const ticket = request;
    try {
      await navigator.clipboard.writeText(snippet.value);
      if (ticket === request) alert("Copied. Merge the settings, then continue.");
    } catch {
      if (ticket === request) { snippet.select(); alert("Copy the selected text manually."); }
    }
  };
  next.onclick = () => {
    if ($("mcp-verify").hidden) { step(true); $("mcp-refresh").focus(); check(); }
    else { request++; step(false); copy.focus(); }
  };
  $("mcp-refresh").onclick = check;
})();
const tabs = [...document.querySelectorAll("[data-tab]")];
const statuses = {
  running: "Running", completed: "Finished", timeout: "Timed out",
  changed: "Files changed during the check", launch_error: "Launch error",
  fingerprint_error: "File fingerprint error", stop_unconfirmed: "Stop not confirmed",
  lingering: "The command left child processes", internal_error: "Could not save the result",
  interrupted: "Attempt interrupted",
};
const runStatuses = {
  following: "following", completed: "Agent finished its turn", failed: "Agent reported an error",
  quota: "Quota or rate limit", auth: "Agent had no access", incomplete: "No final event; needs a look",
  duplicate: "Already counted from another log",
};
const runLabel = (status) => runStatuses[status] || status;
const attemptLabel = (attempt) => attempt.outcome || statuses[attempt.status];
let token, report, active, decision, summary, file, rendered;
let refreshRevision = 0;
let pollTimer;
let selected = sessionStorage.getItem("adbl-card");
let tab = "brief";

async function api(route, query = {}, data) {
  const url = new URL("/api/" + route, location.origin);
  for (const [key, value] of Object.entries(query)) url.searchParams.set(key, value);
  const response = await fetch(url, data === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-CSRF-Token": token},
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "Request failed");
  return result;
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(text, action, className) {
  const element = node("button", text, className);
  element.type = "button";
  element.addEventListener("click", () => perform(action));
  return element;
}

function message(error, dialog) {
  const area = dialog ? dialog.querySelector(".dialog-error") : $("error");
  area.hidden = !error;
  area.textContent = error ? error.message : "";
}

async function perform(action, dialog) {
  message(null, dialog);
  try { await action(); }
  catch (error) { message(error, dialog); }
}

function changeTab(name) {
  tab = name;
  renderContent();
}

async function taskList() {
  const tasks = await api("tasks");
  if (!tasks.some((task) => task.id === selected)) selected = tasks[0]?.id;
  $("tasks").replaceChildren(...tasks.map((task) => {
    const item = button(task.id + " · " + task.goal, () => select(task.id));
    item.dataset.task = task.id;
    if (task.budget_state && task.budget_state !== "ok") markBudget(item, task.budget_state);
    item.setAttribute("aria-current", String(task.id === selected));
    return item;
  }));
}

async function select(id) {
  selected = id;
  sessionStorage.setItem("adbl-card", id);
  for (const item of $("tasks").children) {
    item.setAttribute("aria-current", String(item.dataset.task === id));
  }
  file = undefined;
  tab = "brief";
  await refresh();
}

function formatTime(value) {
  return new Date(value).toLocaleString("en-GB");
}

async function refresh() {
  const id = selected;
  if (!id) return;
  const revision = ++refreshRevision;
  const current = await api("task", {task: id});
  if (selected !== id || revision !== refreshRevision) return;
  report = current;
  document.dispatchEvent(new Event("cardloaded"));
  $("empty").hidden = true;
  $("card").hidden = false;
  const latest = current.attempts.at(-1);
  $("identity").textContent = current.task.id;
  $("goal").textContent = current.task.goal;
  const follows = current.runs.filter(run => run.status === "following");
  const followed = follows.at(-1);
  const lastRun = followed || current.runs.at(-1);
  $("stop-follow").hidden = follows.length !== 1;
  const list = $("parallel-follows");
  list.hidden = follows.length < 2;
  list.replaceChildren(...(list.hidden ? [] : follows.map(run => {
    const row = node("li", runIdentity(run) + " · " + followStatus(run));
    row.append(" ", button("Stop following " + run.executor + " #" + run.id, () => stopFollow(id, run.id)));
    return row;
  })));
  $("status").textContent = (current.closed ? "Accepted" : "Open") +
    (latest ? " · " + attemptLabel(latest) : " · Not checked yet") +
    criteriaSummary(current.criteria, current.closed) +
    (follows.length > 1 ? " · Agent logs: " + follows.length + " following" :
      lastRun ? " · Agent log: " + (followed ? followStatus(followed) : runLabel(lastRun.status)) : "") +
    (!followed && current.usage?.total.runs ? " · " + usageLine(current.usage.total) : "");
  const charge = current.reported_charge;
  const chargeLine = $("reported-charge");
  chargeLine.hidden = !current.runs.length || !charge;
  const charges = charge?.currencies ? formatCharges(charge.currencies) : charge?.usd != null ? "$" + charge.usd + " USD" : "";
  chargeLine.textContent = !charge ? "" :
    (charges ? "Reported charges · " + charges + (charge.following_runs ? " so far" : "") : "Reported charges unavailable") +
    (charge.runs_without_full_charge === 0 ? "" : " · " + charge.runs_without_full_charge + (charge.runs_without_full_charge === 1 ? " run" : " runs") + " with incomplete charges");
  $("check").disabled = Boolean(current.tree_blocker);
  $("close").disabled = current.closed || Boolean(current.tree_blocker) ||
    current.criteria.some((criterion) => !["confirmed", "protected"].includes(criterion.state));
  const policy = current.risk;
  const riskText = policy?.high_files.length ? "High-risk files changed: " + policy.high_files.join(", ")
    : !current.closed && policy?.policy_blocker ? policy.policy_blocker
    : policy?.ready && !current.closed ? "Ready to accept by policy (low risk)" : "";
  $("risk-status").hidden = !riskText;
  $("risk-status").textContent = riskText;
  $("close-policy").hidden = !policy?.ready || current.closed;
  $("close-policy").disabled = Boolean(current.tree_blocker);
  showBudget(current.budget);
  renderGuidance(current);
  $("latest").hidden = !latest;
  if (tab === "work") workspace.tick(current);
  const next = JSON.stringify([tab, current]);
  if (rendered !== next) {
    rendered = next;
    renderContent();
  }
}

function openFile(path, label = path) {
  return button(label, async () => {
    const id = selected;
    const result = await api("file", {task: id, file: path});
    if (selected !== id) return;
    file = result;
    changeTab("diff");
    $("shown-file").focus();
  }, "link");
}

function budgetText(budget) {
  const parts = [];
  if (budget.limit.usd != null) {
    const usd = budget.amounts.USD;
    parts.push(usd == null ? "USD spend not reported against $" + budget.limit.usd
      : "$" + usd + " of $" + budget.limit.usd + " (" + budget.percent.usd + "%)");
  }
  if (budget.limit.tokens != null) {
    parts.push(budget.tokens.toLocaleString("en-US") + " of " +
      budget.limit.tokens.toLocaleString("en-US") + " tokens (" + budget.percent.tokens + "%)");
  }
  const foreign = Object.entries(budget.amounts).filter(([currency]) => currency !== "USD")
    .map(([currency, value]) => currency + " " + value);
  if (budget.limit.usd != null && budget.without_usd_price) {
    foreign.push(budget.without_usd_price.toLocaleString("en-US") + " tokens without a USD price");
  }
  if (foreign.length) parts.push(foreign.join(" and ") + " not compared with the USD budget");
  return "Budget: " + parts.join(" · ") + " · " + budget.state;
}

function showBudget(budget) {
  const line = $("budget-status");
  line.hidden = !budget;
  line.textContent = budget ? budgetText(budget) : "";
  line.dataset.state = budget?.state || "";
  const item = [...$("tasks").children].find(entry => entry.dataset.task === selected);
  if (item) markBudget(item, budget?.state);
}

function markBudget(item, state) {
  item.querySelector(".budget-badge")?.remove();
  if (state === "warning" || state === "exceeded") {
    const badge = node("span", " · Budget " + state, "budget-badge");
    badge.dataset.state = state;
    item.append(badge);
  }
}

function costCell(total) {
  if (!total) return "—";
  const format = value => Number(value).toLocaleString("en-US", {maximumFractionDigits: 0});
  const tokens = total.tokens;
  const tokenLine = format(tokens.input_tokens) + " in · " + format(tokens.cached_input_tokens) +
    " cached · " + format(tokens.output_tokens) + " out" +
    (Number(tokens.reasoning_output_tokens) ? " · " + format(tokens.reasoning_output_tokens) + " reasoning" : "");
  const charges = formatCharges(total.amounts);
  const line = node("span", charges ? charges + " · " + tokenLine : tokenLine);
  line.title = total.not_reported + " requests without complete usage or price";
  return line;
}

async function loadCost() {
  const query = {by: $("cost-group").value};
  if ($("cost-since").value) query.since = $("cost-since").value;
  if ($("cost-until").value) query.until = $("cost-until").value;
  const result = await api("cost", query);
  $("cost-period-note").textContent =
    "Accepted by decision date. Observed spend by request date. Inclusive UTC dates. " +
    "Cards over budget in this period: " + result.cards_over_budget + ".";
  const download = $("cost-csv");
  download.href = "/api/cost.csv?" + new URLSearchParams(query);
  download.hidden = false;
  const table = node("table");
  table.setAttribute("aria-label", "Cost of verified results");
  const head = table.createTHead().insertRow();
  for (const label of ["Group", "Accepted", "Accepted spend", "Avg per accepted card", "Observed spend",
    "Without decision", "Not reported"]) {
    const col = node("th", label);
    col.scope = "col";
    head.append(col);
  }
  const body = table.createTBody();
  for (const group of result.rows) {
    const row = body.insertRow();
    const name = node("th", group.group);
    name.scope = "row";
    row.append(name, node("td", group.accepted_cards));
    for (const total of [group.accepted_usage, group.per_accepted_card, group.observed_usage, group.unresolved_usage]) {
      const cell = row.insertCell();
      cell.append(costCell(total));
    }
    row.append(node("td", group.observed_usage.not_reported));
  }
  $("cost-results").replaceChildren(result.rows.length ? table : node("p", "No results in this period."));
}

$("cost-stats").onclick = () => {
  $("cost-dialog").showModal();
  $("cost-period").requestSubmit();
};
submit("cost-period", loadCost);

function renderContent() {
  if (!report) return;
  for (const item of tabs) {
    item.setAttribute("aria-selected", String(item.dataset.tab === tab));
    item.tabIndex = item.dataset.tab === tab ? 0 : -1;
  }
  const content = $("content");
  content.setAttribute("aria-labelledby", "tab-" + tab);
  if (tab === "work") {
    workspace.mount(content, report);
    return;
  }
  workspace.stop();
  content.replaceChildren();
  if (report.tree_blocker) {
    const blocker = report.tree_blocker;
    content.append(node("p", blocker.reason || "Check running · attempt " + blocker.id));
    if (["stop_unconfirmed", "interrupted"].includes(blocker.status)) {
      content.append(button("Record a stop decision", () => openDecision(blocker.id)));
    }
  }
  if (tab === "brief") {
    content.append(node("h3", "Repository"), node("p", report.task.repo),
      node("p", "Base revision · " + report.task.base));
    content.append(
      node("h3", "Check command"), node("pre", JSON.stringify(report.check.argv)),
      node("h3", "Criteria"));
    if (report.risk) {
      const policy = report.risk;
      content.append(node("p", [
        "Default risk " + policy.default + " (" + policy.sources.default + ")",
        "High paths " + (policy.high_paths.join(", ") || "none") + " (" + policy.sources.high_paths + ")",
        "Low paths " + (policy.low_paths.join(", ") || "none") + " (" + policy.sources.low_paths + ")",
      ].join(" · ")));
    }
    const list = node("ul");
    for (const item of report.criteria) {
      list.append(node("li", item.id + " · " + item.label + (item.pr ? " · PR " + item.pr : "") +
        (item.risk ? " · " + item.risk.level + " (" + item.risk.source + ")" : "")));
    }
    content.append(list);
  } else if (tab === "history") {
    for (const entry of report.publications || []) {
      content.append(node("p", formatTime(entry.at) + " · GitHub " + entry.kind + " · " + entry.result));
    }
    if (report.usage?.total.runs) {
      content.append(node("h3", "Agent usage"));
      content.append(node("p", usageLine(report.usage.total)));
      const names = Object.keys(report.usage.executors);
      if (names.length > 1) {
        for (const name of names) content.append(node("p", name + " · " + usageLine(report.usage.executors[name])));
      }
      if (report.usage.total.cost === null && report.usage.total.notes.length) {
        content.append(node("p", "No cost: " + report.usage.total.notes.join("; ")));
      }
    }
    if (report.budget_events?.length) {
      content.append(node("h3", "Budget history"));
      for (const entry of report.budget_events) {
        content.append(node("p", formatTime(entry.at) + " · log " + entry.run + " · " + budgetText(entry.data)));
      }
    }
    content.append(node("h3", "Agent logs"), button("Attach OpenRouter receipts", openReceipts));
    if (!report.runs.length) content.append(node("p", "No agent logs attached yet."));
    for (const run of [...report.runs].reverse()) {
      const row = node("div", undefined, "entry");
      row.append(button("Log " + run.id + " · " + run.executor + " · " + runLabel(run.status),
        () => showLog(report.task.id, run.id), "link"),
        node("p", (run.finished ? formatTime(run.finished) + " · " : "") + run.log));
      if (run.reason) row.append(node("p", run.reason));
      row.append(node("p", "Usage · " + usageText(run.status === "following" ? activeUsage(run) : run.usage)));
      if (run.live?.model || run.live?.provider) row.append(node("p", runIdentity(run)));
      const charge = run.reported_charge;
      if (charge) {
        row.append(node("p", "OpenRouter receipts · " + charge.receipts + " of " + charge.requests + " requests" +
          (charge.usd === null ? "" : " · $" + charge.usd + " USD")));
        if (charge.discrepancy && Object.keys(charge.discrepancy).length) {
          row.append(node("p", "Provider receipts and agent log report different usage."));
        }
        for (const model of charge.models) {
          row.append(node("p", [run.executor, model.model, model.provider].join(" → ") +
            " · $" + model.usd + " USD · " + usageText(model.usage)));
        }
      }
      if (run.live?.problem) row.append(node("p", run.live.problem));
      if (run.live?.partial_usage) row.append(node("p", "The source omitted some token counts."));
      if (run.live?.excluded_usage) row.append(node("p", "Original log total · " + usageText(run.live.excluded_usage)));
      if (run.live?.differences && Object.keys(run.live.differences).length) {
        const details = Object.entries(run.live.differences).map(([key, value]) =>
          key.replaceAll("_", " ") + " " + value.session + " / " + value.final);
        row.append(node("p", "Session / main log mismatch · " + details.join(", ")));
      }
      for (const model of run.live?.by_model || []) {
        if (model.provider || (run.live.by_model?.length || 0) > 1) {
          const funds = formatCharges(model.amounts) || (model.included ? "included in plan" : "charge not reported");
          const source = [run.executor, model.model || "Unknown model", model.provider].filter(Boolean).join(" → ");
          row.append(node("p", source + " · " + usageText(model.usage) + " · " + funds));
        }
      }
      if (run.turns.length) row.append(turnTable(run.turns, run.live?.unreported_turns));
      if (run.final_message) {
        const said = node("details");
        said.append(node("summary", "Agent's final message (not verified by the panel)"),
          node("pre", run.final_message));
        row.append(said);
      }
      content.append(row);
    }
    if (report.proposals.length) {
      content.append(node("h3", "Proposals"));
      for (const item of report.proposals) content.append(node("p", item.title + " · " + item.source));
    }
    content.append(node("h3", "Check attempts"));
    if (!report.attempts.length) content.append(node("p", "No checks yet."));
    for (const attempt of [...report.attempts].reverse()) {
      const row = node("div", undefined, "entry");
      row.append(button("Attempt " + attempt.id + " · " + attemptLabel(attempt),
        () => showRun(report.task.id, attempt.id), "link"), node("p", formatTime(attempt.started)));
      if (attempt.reason) row.append(node("p", attempt.reason));
      content.append(row);
    }
    for (const item of [...report.decisions].reverse()) {
      const row = node("section", undefined, "entry");
      row.append(node("h3", "Decision · " + item.who), node("p", item.basis),
        node("p", formatTime(item.at)), node("p", "Attempt " + item.attempt));
      if (item.manual.length) row.append(node("p", "Manual review · " + item.manual.join(", ")));
      content.append(row);
    }
    for (const item of report.summaries) {
      const row = node("details", undefined, "entry");
      row.append(node("summary", "Summary · " + formatTime(item.at)), node("pre", item.body));
      content.append(row);
    }
    for (const item of report.tree_reviews) {
      content.append(node("p", "Stop of attempt " + item.attempt + " · " + item.who + " · " + item.basis));
    }
  } else if (tab === "diff") {
    content.append(node("h3", "Changes against the base"));
    if (!report.files.length) content.append(node("p", "The working tree matches the base."));
    for (const name of report.files) {
      const row = node("div");
      row.append(openFile(name));
      content.append(row);
    }
    if (file) {
      const title = node("h3", file.file);
      title.id = "shown-file";
      title.tabIndex = -1;
      content.append(title, node("pre", file.diff || file.content || "Nothing to show."));
    }
  } else {
    content.append(node("p", "Current fingerprint · " + report.fingerprint.slice(0, 12)));
    if (report.test_comparison) content.append(comparisonEvidence(report.test_comparison));
    for (const item of report.criteria) {
      const row = node("section", undefined, "entry");
      row.append(node("h3", item.id + " · " + item.label),
        node("p", report.closed && item.state === "protected" && !item.acceptance_note
          ? "accepted after manual review" : item.label_state, item.state));
      if (item.acceptance_note) row.append(node("p", item.acceptance_note));
      if (item.reason) row.append(node("p", item.reason));
      if (item.risk_reasons?.high_risk_criterion) row.append(node("p", "High risk: owner review required"));
      if (item.risk_reasons?.high_risk_path) row.append(node("p", "High-risk files changed: " + item.risk_reasons.high_risk_path));
      if (item.evidence) {
        const evidence = item.evidence;
        const details = evidence.details;
        if (details.api_presence) {
          row.append(node("p", details.api_presence.label + " · " + details.api_presence.target));
        }
        if (details.proof) row.append(proofEvidence(details.proof));
        row.append(button("Evidence · attempt " + evidence.attempt,
          () => showRun(report.task.id, evidence.attempt), "link"));
        if (details.test) row.append(node("p", details.test),
          node("p", "Current run · " + details.status));
        if (details.base) {
          const base = details.base;
          const attempt = base.attempt ? " · attempt " + base.attempt : "";
          row.append(node("p", "Base run · " + base.status + attempt));
          if (base.reason && base.reason !== item.reason) row.append(node("p", base.reason));
          if (base.message) row.append(node("p", base.message));
          if (base.location) row.append(node("p", base.location));
          if (base.failed_parameters?.length) {
            row.append(node("p", "Base parameters failed · " + base.failed_parameters.join(", ")));
          }
          if (base.hint) row.append(node("p", base.hint));
        }
        if (details.message) row.append(node("p", details.message));
        if (details.parameters !== undefined) {
          const failures = details.failed_parameters;
          row.append(node("p", "Parameters · " + details.parameters +
            (failures.length ? " · Failed · " + failures.join(", ") : "")));
        }
        if (item.pr) row.append(...prEvidence(details));
        if (details.location) {
          const path = details.location.slice(0, details.location.lastIndexOf(":"));
          row.append(openFile(path, details.location));
        }
        if (details.expected !== undefined) {
          row.append(node("p", "Expected · " + details.expected),
            node("p", "Actual · " + details.actual));
        }
      }
      for (const path of item.protected_files) row.append(openFile(path, "Check diff · " + path));
      content.append(row);
    }
  }
}

function comparisonEvidence(comparison) {
  const row = node("section", undefined, "entry");
  row.append(node("h3", "Tests compared with the base"),
    node("p", "Base · " + (comparison.base_count ?? "unavailable") +
      " · Current · " + (comparison.current_count ?? "unavailable")));
  for (const [label, tests] of [["Missing tests", comparison.missing], ["Newly skipped tests", comparison.newly_skipped]]) {
    if (!tests.length) continue;
    const list = node("ul");
    for (const test of tests) list.append(node("li", test));
    row.append(node("p", label), list);
  }
  if (comparison.base_count === null || comparison.current_count === null) {
    row.append(node("p", comparison.reason));
  } else if (!comparison.reason) {
    row.append(node("p", "No missing or newly skipped tests."));
  }
  return row;
}

function prEvidence(details) {
  const parts = [];
  if (details.error) return [node("p", "Read with · " + details.command.join(" ") + " · " + formatTime(details.at))];
  const link = node("a", details.pr);
  if (/^https:\/\/github\.com\//.test(details.pr || "")) {
    link.href = details.pr;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  }
  parts.push(link, node("p", "PR state · " + details.state + (details.merged_at ? " · merged " + formatTime(details.merged_at) : "")),
    node("p", "Head · " + (details.head || "n/a") + (details.merge_commit ? " · merge commit " + details.merge_commit : "")),
    node("p", "Read with · " + details.command.join(" ") + " · " + formatTime(details.at)));
  const checks = node("ul");
  for (const check of details.checks) checks.append(node("li", (check.passed ? "✓ " : "✗ ") + check.name + " · " + check.result));
  if (!details.checks.length) checks.append(node("li", "No CI checks on this PR"));
  parts.push(checks);
  return parts;
}

async function pollRun() {
  const id = active;
  if (!id) return;
  const attempt = await api("attempt", id);
  if (active !== id) return;
  $("run-result").textContent = attemptLabel(attempt) + (attempt.reason ? " · " + attempt.reason : "");
  for (const output of ["stdout", "stderr"]) {
    if ($(output).textContent !== attempt[output]) $(output).textContent = attempt[output];
  }
  if (attempt.status !== "running" && id.running) {
    id.running = false;
    if (selected === id.task) await refresh();
  }
}

async function showRun(task, attempt) {
  active = {task, attempt, running: true};
  sessionStorage.setItem("adbl-run", JSON.stringify({task, attempt}));
  $("run-title").textContent = "Attempt " + attempt;
  $("run-result").textContent = "Loading...";
  $("stdout").textContent = $("stderr").textContent = "";
  if (!$("run-dialog").open) $("run-dialog").showModal();
  await pollRun();
}

function usageText(usage) {
  if (!usage) return "n/a";
  const value = (key) => usage[key] == null ? "n/a" : usage[key];
  return "input " + value("input_tokens") + " (cached " + value("cached_input_tokens") + "), output " +
    value("output_tokens") + " tokens";
}

function formatCharges(amounts = {}) {
  return Object.entries(amounts).map(([currency, amount]) =>
    (currency === "USD" ? "$" : "") + amount + " " + currency).join(" · ");
}

function runIdentity(run) {
  return [run.executor, run.live?.model, run.live?.provider].filter(Boolean).join(" → ");
}

function activeUsage(run) {
  if (run.live?.usage) return run.live.usage;
  return run.live?.not_reported ? null : run.usage;
}

function limitWindow(minutes) {
  if (minutes === 10080) return "week";
  if (minutes % 1440 === 0) return (minutes / 1440) + " d";
  return minutes % 60 === 0 ? (minutes / 60) + " h" : minutes + " min";
}

function followStatus(run) {
  const age = run.last_event ? Math.max(0, Math.floor((Date.now() - Date.parse(run.last_event)) / 1000)) : null;
  const used = activeUsage(run);
  const usage = used ? usageText(used) + (run.live?.usage ? " · live" : "")
    : run.live?.not_reported ? "live usage not reported by the provider" : "n/a";
  const limits = run.live?.limits?.map(slot => limitWindow(slot.window_minutes) + " " + slot.used_percent + " %");
  const finished = run.live?.open === false && run.live?.turn > 0 && run.turns.length > 0;
  const phase = finished ? "turn finished, waiting for more turns" : "following";
  return phase + " · turn " + (run.live?.turn ?? run.turns.length) + " · " + usage +
    (run.cost == null ? "" : " · est. $" + run.cost.toFixed(4)) +
    (limits?.length ? " · Codex limit: " + limits.join(" · ") : "") +
    (run.live?.problem ? " · " + run.live.problem : "") +
    (age === null ? " · awaiting events" : " · last event " + age + " s ago");
}

function turnTable(turns, unreported) {
  const show = usage => unreported && usage && !Object.values(usage).some(value => value > 0)
    ? "not reported" : usageText(usage);
  const table = node("table");
  const head = node("tr");
  for (const title of ["Turn", "Tokens", "Cumulative tokens"]) {
    const cell = node("th", title);
    cell.scope = "col";
    head.append(cell);
  }
  const headers = node("thead");
  headers.append(head);
  const body = node("tbody");
  turns.forEach((turn, index) => {
    const row = node("tr");
    row.append(node("td", String(index + 1)), node("td", show(turn.usage)), node("td", show(turn.total)));
    body.append(row);
  });
  table.append(headers, body);
  return table;
}

function usageLine(usage) {
  const number = (value) => value.toLocaleString("en-US");
  let text = "Agent usage: " + usage.runs + (usage.runs === 1 ? " run" : " runs") +
    " · input " + number(usage.input_tokens) + " (cached " + number(usage.cached_input_tokens) +
    ") · output " + number(usage.output_tokens);
  if (usage.cost !== null) text += " · estimated $" + usage.cost.toFixed(4);
  if (usage.runs_without_usage) text += " · " + usage.runs_without_usage + " without usage data";
  return text;
}

function criteriaSummary(criteria, closed) {
  const names = {confirmed: "confirmed", failed: "failed", stale: "stale",
    protected: closed ? "test changed, accepted after manual review" : "test changed, manual review needed", unchecked: "not checked"};
  const groups = {};
  for (const item of criteria) {
    const base = item.evidence?.details?.base;
    const technical = item.state === "protected" && (base?.diagnostic || base?.import_error);
    const key = item.acceptance_note ? item.label_state
      : technical ? (closed ? "accepted after manual review" : item.label_state) : item.state;
    (groups[key] ||= []).push(item.id);
  }
  return " · Criteria: " + Object.entries(groups)
    .map(([state, ids]) => (names[state] || state) + " (" + ids.join(", ") + ")").join("; ");
}

async function showLog(task, run) {
  $("log-title").textContent = "Agent log " + run;
  $("log-result").textContent = "Loading...";
  $("log-events").replaceChildren();
  if (!$("log-dialog").open) $("log-dialog").showModal();
  let after = 0;
  for (;;) {
    const log = await api("run", {task, run, after});
    $("log-meta").textContent = log.executor + " · " + log.exe + (log.thread_id ? " · session " + log.thread_id : "");
    $("log-result").textContent = runLabel(log.status) + (log.reason ? " · " + log.reason : "") +
      " · usage: " + usageText(log.usage);
    for (const event of log.events) {
      const item = node("li");
      item.dataset.type = event.type;
      const text = event.type === "agent_message" ? "Agent message (not verified by the panel): " + event.text
        : event.text;
      item.append(node("span", "#" + event.seq), node("time", new Date(event.at).toLocaleTimeString("en-GB")),
        node("span", text));
      $("log-events").append(item);
      after = event.seq;
    }
    if (log.events.length < 500) break;
  }
}

function needsOwner(item) {
  return item.state === "protected" || (item.state === "confirmed" && Object.keys(item.risk_reasons || {}).length > 0);
}

function openDecision(stopAttempt, byPolicy = false) {
  const modal = $("decision-dialog");
  message(null, modal);
  $("who").value = "";
  $("basis").value = byPolicy ? "promotion policy: low risk" : "";
  $("basis").readOnly = byPolicy;
  decision = {task: selected, fingerprint: report.fingerprint, stopAttempt, byPolicy};
  $("decision-title").textContent = stopAttempt ? "Stop decision" : byPolicy ? "Accept by policy" : "Accept and close";
  $("manual").replaceChildren();
  if (stopAttempt) {
    $("manual").append(node("p", "Confirm that you checked the processes stopped before running again."));
  } else {
    for (const item of report.criteria.filter(needsOwner)) {
      const label = node("label");
      const input = node("input");
      input.type = "checkbox";
      input.value = item.id;
      label.append(input, " I reviewed " + item.id + (item.risk ? " · " + item.risk.level + " risk" : " · test changes"));
      $("manual").append(label);
    }
  }
  modal.showModal();
}

function submit(form, action) {
  const element = $(form);
  element.addEventListener("submit", (event) => {
    event.preventDefault();
    const submitter = event.submitter;
    if (submitter) submitter.disabled = true;
    perform(() => action(event), element.closest("dialog")).finally(() => {
      if (submitter) submitter.disabled = false;
    });
  });
}

const reasonLabels = {
  test_not_sensitive: "Test passes after reverting the change",
  weak_test: "Test missed mutations",
  flaky: "Test result changed across repeats",
  test_weakened: "A check was skipped or weakened",
  proof_incomplete: "Test proof incomplete",
  high_risk_path: "High-risk files changed",
  run_failures: "Tests failed in the last run",
  high_risk_criterion: "High-risk criterion",
  test_files_changed: "Check files changed",
  base_unavailable: "Base check unavailable",
  tests_missing: "Tests missing",
  tests_skipped: "Tests newly skipped",
  base_list_unavailable: "Base test list unavailable",
  other: "Other",
  test_passes_on_base: "Test passes on the base",
  failed: "Criterion failed",
};

function reviewRows(title, categories) {
  const section = node("section");
  section.append(node("h3", title));
  const entries = Object.entries(categories);
  if (!entries.length) {
    section.append(node("p", "No recorded reasons in this period."));
    return section;
  }
  const table = node("table");
  table.setAttribute("aria-label", title);
  const header = table.createTHead().insertRow();
  for (const heading of ["Reason", "Cards", "Checks", "Accepted manually", "Example cards"]) {
    const cell = node("th", heading);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const [category, stats] of entries) {
    const row = body.insertRow();
    const label = node("th", reasonLabels[category] || category);
    label.scope = "row";
    row.append(label);
    for (const value of [stats.cards, stats.checks, stats.accepted_manually, stats.example_cards.join(", ")]) {
      row.append(node("td", value));
    }
  }
  section.append(table);
  return section;
}

async function loadReviewStats() {
  const query = {};
  if ($("review-since").value) query.since = $("review-since").value;
  if ($("review-until").value) query.until = $("review-until").value;
  const result = await api("review-stats", query);
  $("review-coverage").textContent = result.unrecorded_attempts
    ? result.coverage_note + " · Earlier checks in this period: " + result.unrecorded_attempts
    : "";
  $("review-results").replaceChildren(
    reviewRows("Needs manual review", result.manual), reviewRows("Failed criteria", result.failures));
}

const reviewDialog = $("review-stats-dialog");
$("review-stats").onclick = () => {
  reviewDialog.showModal();
  $("review-period").requestSubmit();
};
submit("review-period", loadReviewStats);

for (const item of tabs) {
  item.addEventListener("click", () => changeTab(item.dataset.tab));
  item.addEventListener("keydown", (event) => {
    const offset = {ArrowLeft: -1, ArrowRight: 1}[event.key];
    if (!offset) return;
    event.preventDefault();
    const target = tabs[(tabs.indexOf(item) + offset + tabs.length) % tabs.length];
    changeTab(target.dataset.tab);
    target.focus();
  });
}
for (const item of document.querySelectorAll("[data-dismiss]")) {
  item.onclick = () => item.closest("dialog").close();
}
$("run-dialog").addEventListener("close", () => {
  active = undefined;
  sessionStorage.removeItem("adbl-run");
});
function openReceipts() {
  message(null, $("receipts-dialog"));
  $("receipt-path").value = "";
  $("receipts-dialog").showModal();
}

submit("receipts-form", async () => {
  await api("receipts", {}, {task: selected, path: $("receipt-path").value});
  $("receipts-dialog").close();
  await refresh();
});

$("attach").onclick = () => {
  message(null, $("attach-dialog"));
  $("log-path").value = $("log-executor").value = "";
  $("attach-dialog").showModal();
};
$("manual-card").onclick = () => {
  message(null, $("new-dialog"));
  $("new-dialog").showModal();
};
$("brief").placeholder = JSON.stringify({
  id: "T-12", goal: "Tell zero progress apart from missing data",
  repo: "./sample clone", base: "main", check: "progress",
  criteria: [{id: "C1", label: "Shows 0%", test: "test_zero_is_not_missing"}],
}, null, 2);
$("check").onclick = () => perform(async () => {
  $("check").disabled = true;
  const task = selected;
  try {
    const result = await api("check", {}, {task});
    await showRun(task, result.attempt);
  } finally { await refresh(); }
});
$("certificate").onclick = () => perform(async () => {
  const task = selected;
  const result = await api("certificate", {task});
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([result.html], {type: "text/html"}));
  link.download = "certificate-" + task.replace(/[^a-z0-9_-]/gi, "_") + ".html";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
});
$("close").onclick = () => openDecision();
$("close-policy").onclick = () => openDecision(undefined, true);
$("latest").onclick = () => perform(() => showRun(selected, report.attempts.at(-1).id));
$("handoff").onclick = () => perform(async () => {
  const task = selected;
  summary = {...await api("summary", {task}), task};
  $("summary").value = summary.body;
  message(null, $("summary-dialog"));
  $("summary-dialog").showModal();
});

submit("new-form", async () => {
  const result = await api("tasks", {}, {brief: JSON.parse($("brief").value)});
  $("new-dialog").close();
  $("brief").value = "";
  await taskList();
  await select(result.id);
});
async function stopFollow(task, run) {
  await api("stop-follow", {}, {task, run});
  await refresh();
}

$("stop-follow").onclick = () => perform(async () => {
  const run = report.runs.findLast(item => item.status === "following");
  if (run) await stopFollow(selected, run.id);
});

submit("attach-form", async (event) => {
  const task = selected;
  const follow = event.submitter?.value === "follow";
  const result = await api(follow ? "follow-log" : "attach-log", {}, {task, path: $("log-path").value,
    protocol: $("log-protocol").value, executor: $("log-executor").value, role: $("log-role").value});
  $("attach-dialog").close();
  tab = "history";
  await refresh();
  if (follow) schedulePoll(100);
  else await showLog(task, result.run);
});
submit("decision-form", async () => {
  const values = {who: $("who").value, basis: $("basis").value};
  const unchecked = [...$("manual").querySelectorAll("input[type=checkbox]:not(:checked)")];
  if (!decision.stopAttempt && unchecked.length) {
    throw Error("Review the evidence and tick the required criteria: " +
      unchecked.map((item) => item.value).join(", "));
  }
  if (decision.stopAttempt) {
    await api("resolve-stop", {}, {attempt: decision.stopAttempt, ...values});
  } else await api("close", {}, {
    task: decision.task, fingerprint: decision.fingerprint, by_policy: decision.byPolicy, ...values,
    manual: [...$("manual").querySelectorAll("input:checked")].map((item) => item.value),
  });
  tab = "history";
  await refresh();
  $("decision-dialog").close();
});
submit("summary-form", async () => {
  await api("summary", {}, {task: summary.task, fingerprint: summary.fingerprint,
                           body: $("summary").value});
  $("summary-dialog").close();
  tab = "history";
  await refresh();
});

async function initialize() {
  token = (await api("session")).token;
  $("mcp-open").disabled = false;
  await adapterState();
  setInterval(() => perform(() => adapterState(true)), 4000);
  await taskList();
  if (!selected) return;
  await select(selected);
  const remembered = JSON.parse(sessionStorage.getItem("adbl-run") || "null");
  const latest = report?.attempts.at(-1);
  if (remembered) await showRun(remembered.task, remembered.attempt);
  else if (latest?.status === "running") await showRun(selected, latest.id);
}

function schedulePoll(delay) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, delay);
}

async function poll() {
  try {
    // Some embedded browsers never send the dialog "close" event: a closed window must not keep polling.
    if (active && !$("run-dialog").open) {
      active = undefined;
      sessionStorage.removeItem("adbl-run");
    }
    if (active) await pollRun();
    else if (selected && !document.querySelector("dialog[open]")) await refresh();
  } catch (error) { message(error); }
  finally {
    const following = report?.runs.some(run => run.status === "following");
    schedulePoll(active ? 650 : (following ? 750 : 2700));
  }
}
perform(initialize).finally(() => schedulePoll(650));


function renderGuidance(current) {
  const guidance = current.guidance;
  const next = $("next-step");
  next.textContent = guidance.label;
  const actions = {check: "check", accept: "close", manual: "close", policy: "close-policy",
    handoff: "handoff", "check-window": "latest"};
  next.onclick = guidance.action === "write-test"
    ? () => perform(() => linkTest(current))
    : () => $(actions[guidance.action]).click();
  for (const id of ["check", "close", "close-policy", "latest", "handoff"]) {
    if (id === "close-policy" && !current.risk?.ready) continue;
    if (id === "latest" && !current.attempts.length) continue;
    $(id).hidden = actions[guidance.action] === id;
  }
  $("why").hidden = current.closed;
  const items = guidance.reasons.map(reason => {
    const row = node("li", (reason.criterion ? reason.criterion + " · " : "") + reason.reason + " · " + reason.action);
    if (reason.test) row.append(" · " + reason.test);
    if (reason.file && current.files.includes(reason.file)) row.append(" ", openFile(reason.file));
    if (reason.attempt) row.append(" ", button("Check log", () => showRun(current.task.id, reason.attempt), "link"));
    return row;
  });
  $("why-reasons").replaceChildren(...(items.length ? items : [node("li", "The card is ready for your decision.")]));
}

let proposedProject;
let discoveredTests = [];

$("new-project").onclick = () => {
  message(null, $("project-dialog"));
  $("project-dialog").showModal();
};

$("project-repo").oninput = () => { $("save-project").disabled = true; };
$("detect-project").onclick = () => perform(async () => {
  proposedProject = await api("project-inspect", {}, {repo: $("project-repo").value});
  $("project-repo").value = proposedProject.repo;
  $("detected-runner").textContent = "Detected " + proposedProject.runner;
  $("project-argv").value = proposedProject.check.argv.join("\n");
  $("project-config").value = proposedProject.repo + ".checks.json";
  $("save-project").disabled = false;
}, $("project-dialog"));

submit("project-form", async () => {
  const repo = proposedProject.repo;
  const check = {...proposedProject.check, argv: $("project-argv").value.split(/\r?\n/).filter(Boolean)};
  const project = await api("project-save", {}, {repo, config: $("project-config").value, check});
  $("guided-repo").value = repo;
  $("guided-config").value = project.config;
  $("project-dialog").close();
  $("new").click();
});

function testChoices(element, selected = "", includePending = true) {
  const options = [new Option(includePending ? "Test not written yet" : "Choose a test", "")];
  for (const name of discoveredTests) options.push(new Option(name, name));
  if (selected && !discoveredTests.includes(selected)) options.push(new Option(selected, selected));
  element.replaceChildren(...options);
  element.value = selected;
}

function criterionField() {
  const row = node("fieldset");
  const title = node("legend", "Expected behavior");
  const expected = node("label", "Describe what should happen");
  const input = node("input");
  input.required = true;
  expected.append(input);
  const test = node("label", "Which test verifies it?");
  const select = node("select");
  testChoices(select);
  test.append(select);
  row.append(title, expected, test);
  $("guided-criteria").append(row);
}

$("new").onclick = () => {
  if (!$("guided-criteria").children.length) criterionField();
  message(null, $("guided-dialog"));
  $("guided-dialog").showModal();
};

$("add-criterion").onclick = criterionField;
$("suggest-tests").onclick = () => perform(async () => {
  const repo = $("guided-repo").value;
  const query = [$("guided-goal").value, ...Array.from($("guided-criteria").querySelectorAll("input"), i => i.value)].join(" ");
  const inspected = await api("project-inspect", {}, {repo, query});
  discoveredTests = inspected.tests;
  for (const select of $("guided-criteria").querySelectorAll("select")) testChoices(select, select.value);
  $("test-suggestions").textContent = discoveredTests.length + " tests found";
}, $("guided-dialog"));

submit("guided-form", async () => {
  const criteria = Array.from($("guided-criteria").children, (row, index) => {
    const test = row.querySelector("select").value;
    return {id: "C" + (index + 1), label: row.querySelector("input").value,
      ...(test ? {test} : {pending_test: true})};
  });
  const brief = {id: $("guided-id").value, goal: $("guided-goal").value, base: $("guided-base").value,
    check: $("guided-check").value, criteria, risk: {default: $("guided-risk").value}};
  if ($("guided-budget").value) brief.budget = {usd: $("guided-budget").value};
  const result = await api("guided-card", {}, {repo: $("guided-repo").value, config: $("guided-config").value, brief});
  $("guided-dialog").close();
  $("guided-criteria").replaceChildren();
  $("guided-id").value = "";
  $("guided-goal").value = "";
  await taskList();
  await select(result.id);
});

let linking;
async function linkTest(current) {
  const criterion = current.criteria.find(item => item.pending_test);
  const inspected = await api("project-inspect", {}, {repo: current.task.repo, query: criterion.label});
  discoveredTests = inspected.tests;
  linking = {task: current.task.id, criterion: criterion.id};
  testChoices($("link-choice"), "", false);
  message(null, $("link-dialog"));
  $("link-dialog").showModal();
}

submit("link-form", async () => {
  await api("link-test", {}, {...linking, test: $("link-choice").value});
  $("link-dialog").close();
  await refresh();
});


function proofEvidence(proof) {
  const panel = node("details");
  const title = proof.valid_mutations != null
    ? "Test proof · caught " + proof.caught + " of " + proof.valid_mutations + " mutations"
    : "Test proof";
  panel.append(node("summary", title));
  if (proof.problem) panel.append(node("p", proof.problem));
  if (proof.repeats?.length) panel.append(node("p", "Repeated results: " + proof.repeats.map(result => result ?? "unavailable").join(", ")));
  for (const issue of proof.weakened || []) {
    panel.append(node("p", issue.reason + " · " + issue.path + ":" + issue.line + " · " + issue.quote));
  }
  for (const change of [...(proof.reverts || []), ...(proof.mutations || [])]) {
    panel.append(node("p", change.outcome + " · " + change.path + ":" + change.line + " · " +
      change.original + " → " + change.replacement));
  }
  return panel;
}

let pendingAdapter, pollingAdapter = false;
async function adapterState(poll = false) {
  if (pollingAdapter) return;
  pollingAdapter = true;
  try {
    let info = await api("adapter");
    if (poll && info.state === "enabled") {
      info = await api("adapter", {}, {action:"poll"});
      const known = new Set([...$("tasks").children].map(item => item.dataset.task));
      if (info.sessions.some(session => !known.has(session.task))) {
        await taskList();
        if (selected && !report) await select(selected);
      }
    }
    $("adapter").textContent = "Adapter · " + info.state;
    if (!$("adapter-dialog").open) {
      pendingAdapter = info.token;
      $("adapter-state").textContent = info.name + " · " + info.state;
      $("adapter-reads").textContent = info.reads.join("\n") || "No routes. Use adapter enable mco --manifest FILE.";
      $("adapter-confirm").hidden = info.state !== "pending";
      $("adapter-disable").hidden = info.state === "disabled";
    }
  } finally { pollingAdapter = false; }
}
$("adapter").onclick = () => perform(async () => {
  await adapterState();
  $("adapter-dialog").showModal();
});
for (const action of ["confirm", "disable"]) {
  $("adapter-" + action).onclick = () => perform(async () => {
    await api("adapter", {}, {action, token:pendingAdapter});
    $("adapter-dialog").close();
    await adapterState(true);
  });
}
