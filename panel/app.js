"use strict";

const $ = (id) => document.getElementById(id);
const tabs = [...document.querySelectorAll("[data-tab]")];
const statuses = {
  running: "Running", completed: "Finished", timeout: "Timed out",
  changed: "Files changed during the check", launch_error: "Launch error",
  fingerprint_error: "File fingerprint error", stop_unconfirmed: "Stop not confirmed",
  lingering: "The command left child processes", internal_error: "Could not save the result",
  interrupted: "Attempt interrupted",
};
const runStatuses = {
  running: "Executor is running", completed: "Executor finished its turn", failed: "Executor error",
  quota: "Quota or rate limit", auth: "No access to the CLI", incomplete: "No final event; needs a look",
  timeout: "Time limit exceeded", stopped: "Stopped by the owner", stop_unconfirmed: "Stop not confirmed",
  launch_error: "Launch error", internal_error: "Could not save the result", interrupted: "Run interrupted",
  lingering: "The executor left child processes",
};
const attemptLabel = (attempt) => attempt.outcome || statuses[attempt.status];
let token, report, active, decision, summary, file, rendered, execActive;
let refreshRevision = 0;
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
  $("empty").hidden = true;
  $("card").hidden = false;
  const latest = current.attempts.at(-1);
  $("identity").textContent = current.task.id;
  $("goal").textContent = current.task.goal;
  const lastRun = current.runs.at(-1);
  $("status").textContent = (current.closed ? "Accepted" : "Open") +
    (latest ? " · " + attemptLabel(latest) : " · Not checked yet") +
    criteriaSummary(current.criteria, current.closed) +
    (lastRun ? " · Executor: " + runStatuses[lastRun.status] : "") +
    (current.usage?.total.runs ? " · " + usageLine(current.usage.total) : "");
  $("check").disabled = Boolean(current.tree_blocker || current.cleanup);
  $("cleanup").hidden = !current.worktree || Boolean(current.cleanup?.finished);
  $("run").disabled = Boolean(current.tree_blocker) || current.closed || !current.executors.length;
  $("latest-run").hidden = !lastRun;
  $("close").disabled = current.closed || Boolean(current.tree_blocker) ||
    current.criteria.some((criterion) => !["confirmed", "protected"].includes(criterion.state));
  $("latest").hidden = !latest;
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

function renderContent() {
  if (!report) return;
  for (const item of tabs) {
    item.setAttribute("aria-selected", String(item.dataset.tab === tab));
    item.tabIndex = item.dataset.tab === tab ? 0 : -1;
  }
  const content = $("content");
  content.setAttribute("aria-labelledby", "tab-" + tab);
  content.replaceChildren();
  if (report.tree_blocker) {
    const blocker = report.tree_blocker;
    content.append(node("p", blocker.reason || "Check running · attempt " + blocker.id));
    if (["stop_unconfirmed", "interrupted"].includes(blocker.status)) {
      content.append(button("Record a stop decision", () => openDecision(blocker.id, blocker.kind)));
    }
  }
  if (tab === "brief") {
    content.append(node("h3", "Repository"), node("p", report.task.repo),
      node("p", "Base revision · " + report.task.base));
    if (report.worktree) {
      content.append(node("p", "Executor worktree · branch " + report.worktree.branch +
        " · original repository " + report.worktree.origin));
    }
    content.append(
      node("h3", "Check command"), node("pre", JSON.stringify(report.check.argv)),
      node("h3", "Criteria"));
    const list = node("ul");
    for (const item of report.criteria) list.append(node("li", item.id + " · " + item.label));
    content.append(list);
  } else if (tab === "history") {
    if (report.cleanup) {
      const cleanup = report.cleanup;
      content.append(node("p", cleanup.finished
        ? "Worktree and branch removed · " + formatTime(cleanup.finished)
        : "Cleanup pending. Use Clean up worktree to retry."));
      if (cleanup.finished) content.append(node("p", "Accepted commit · " + cleanup.head));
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
    content.append(node("h3", "Executor runs"));
    if (!report.runs.length) content.append(node("p", "No executor runs yet."));
    for (const run of [...report.runs].reverse()) {
      const row = node("div", undefined, "entry");
      row.append(button("Run " + run.id + " · " + run.executor + " · " + runStatuses[run.status],
        () => showExec(report.task.id, run.id), "link"), node("p", formatTime(run.started) +
        (run.version ? " · " + run.version : "")));
      if (run.reason) row.append(node("p", run.reason));
      row.append(node("p", "Usage · " + usageText(run.usage)));
      if (run.final_message) {
        const said = node("details");
        said.append(node("summary", "Executor's final message (not verified by the panel)"),
          node("pre", run.final_message));
        row.append(said);
      }
      if (run.check_attempt) row.append(node("p", "Panel check after the run · attempt " + run.check_attempt));
      if (run.reviewed_by) row.append(node("p", "Stop reviewed · " + run.reviewed_by + " · " + run.review_basis));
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
    for (const item of report.criteria) {
      const row = node("section", undefined, "entry");
      row.append(node("h3", item.id + " · " + item.label),
        node("p", item.label_state, item.state));
      if (item.reason) row.append(node("p", item.reason));
      if (item.evidence) {
        const evidence = item.evidence;
        const details = evidence.details;
        row.append(button("Evidence · attempt " + evidence.attempt,
          () => showRun(report.task.id, evidence.attempt), "link"));
        if (details.test) row.append(node("p", details.test));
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
  const value = (key) => usage[key] === undefined ? "n/a" : usage[key];
  return "input " + value("input_tokens") + " (cached " + value("cached_input_tokens") + "), output " +
    value("output_tokens") + " tokens";
}

function usageLine(usage) {
  const number = (value) => value.toLocaleString("en-US");
  let text = "Agent usage: " + usage.runs + (usage.runs === 1 ? " run" : " runs") +
    " · input " + number(usage.input_tokens) + " (cached " + number(usage.cached_input_tokens) +
    ") · output " + number(usage.output_tokens);
  if (usage.cost !== null) text += " · $" + usage.cost.toFixed(4);
  if (usage.runs_without_usage) text += " · " + usage.runs_without_usage + " without usage data";
  return text;
}

function criteriaSummary(criteria, closed) {
  const names = {confirmed: "confirmed", failed: "failed", stale: "stale",
    protected: closed ? "test changed, accepted after manual review" : "test changed, manual review needed", unchecked: "not checked"};
  const groups = {};
  for (const item of criteria) (groups[item.state] ||= []).push(item.id);
  return " · Criteria: " + Object.entries(groups)
    .map(([state, ids]) => (names[state] || state) + " (" + ids.join(", ") + ")").join("; ");
}

async function pollExec() {
  const current = execActive;
  if (!current) return;
  const run = await api("run", {task: current.task, run: current.run, after: current.seq});
  if (execActive !== current) return;
  $("exec-meta").textContent = run.executor + " · " + run.version + " · worktree " + run.cwd +
    (run.thread_id ? " · session " + run.thread_id : "");
  $("exec-result").textContent = (run.reason && run.reason.startsWith(runStatuses[run.status]) ? run.reason
    : runStatuses[run.status] + (run.reason ? " · " + run.reason : "")) +
    (run.status === "running" ? "" : " · usage: " + usageText(run.usage));
  $("exec-stop").disabled = run.status !== "running" || Boolean(run.stop_requested);
  $("exec-check").hidden = !run.check_attempt;
  current.checkAttempt = run.check_attempt;
  if ($("exec-stderr").textContent !== run.stderr_tail) $("exec-stderr").textContent = run.stderr_tail;
  for (const event of run.events) {
    if (event.seq <= current.seq) continue;
    const item = node("li");
    item.dataset.type = event.type;
    item.dataset.seq = event.seq;
    const time = node("time", new Date(event.at).toLocaleTimeString("en-GB"));
    const text = event.type === "agent_message" ? "Executor message (not verified by the panel): " + event.text
      : event.text;
    item.append(node("span", "#" + event.seq), time, node("span", text));
    $("exec-events").append(item);
    current.seq = event.seq;
  }
  if (run.status !== "running" && current.running && !run.events.length) {
    current.running = false;
    if (selected === current.task) await refresh();
  }
}

async function showExec(task, run) {
  execActive = {task, run, seq: 0, running: true};
  sessionStorage.setItem("adbl-exec", JSON.stringify({task, run}));
  $("exec-title").textContent = "Executor · run " + run;
  $("exec-result").textContent = "Loading...";
  $("exec-events").replaceChildren();
  $("exec-stderr").textContent = "";
  if (!$("exec-dialog").open) $("exec-dialog").showModal();
  await pollExec();
}

function openDecision(stopAttempt, kind = "check") {
  const modal = $("decision-dialog");
  message(null, modal);
  $("who").value = $("basis").value = "";
  decision = {task: selected, fingerprint: report.fingerprint, stopAttempt, kind};
  $("decision-title").textContent = stopAttempt ? "Stop decision" : "Accept and close";
  $("manual").replaceChildren();
  if (stopAttempt) {
    $("manual").append(node("p", "Confirm that you checked the processes stopped before running again."));
  } else {
    for (const item of report.criteria.filter((entry) => entry.state === "protected")) {
      const label = node("label");
      const input = node("input");
      input.type = "checkbox";
      input.value = item.id;
      label.append(input, " I reviewed the test changes · " + item.id);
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
    perform(action, element.closest("dialog")).finally(() => {
      if (submitter) submitter.disabled = false;
    });
  });
}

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
$("exec-dialog").addEventListener("close", () => {
  execActive = undefined;
  sessionStorage.removeItem("adbl-exec");
  perform(refresh);
});
$("run").onclick = () => {
  message(null, $("start-dialog"));
  const select = $("executor");
  const previous = select.value;
  const labels = {codex: "Codex CLI", claude: "Claude Code"};
  select.replaceChildren(...report.executors.map((name) => {
    const option = node("option", Object.hasOwn(labels, name) ? labels[name] : name);
    option.value = name;
    return option;
  }));
  if (report.executors.includes(previous)) select.value = previous;
  $("note").value = "";
  $("start-dialog").showModal();
};
$("exec-stop").onclick = () => perform(async () => {
  $("exec-stop").disabled = true;
  await api("run-stop", {}, {run: execActive.run});
  await pollExec();
}, $("exec-dialog"));
$("exec-check").onclick = () => perform(async () => {
  const {task, checkAttempt} = execActive;
  $("exec-dialog").close();
  await showRun(task, checkAttempt);
});
$("latest-run").onclick = () => perform(() => showExec(selected, report.runs.at(-1).id));
$("new").onclick = () => {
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
$("close").onclick = () => openDecision();
$("cleanup").onclick = () => {
  const dialog = $("cleanup-dialog");
  message(null, dialog);
  dialog.showModal();
};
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
submit("start-form", async () => {
  const task = selected;
  const result = await api("run", {}, {task, executor: $("executor").value, note: $("note").value});
  $("start-dialog").close();
  await refresh();
  await showExec(task, result.run);
});
submit("cleanup-form", async () => {
  await api("cleanup", {}, {task: selected});
  $("cleanup-dialog").close();
  $("tab-history").click();
  $("tab-history").focus();
  await refresh();
});
submit("decision-form", async () => {
  const values = {who: $("who").value, basis: $("basis").value};
  const unchecked = [...$("manual").querySelectorAll("input[type=checkbox]:not(:checked)")];
  if (!decision.stopAttempt && unchecked.length) {
    throw Error("The test differs from the base. Review its diff on the Review tab and tick: " +
      unchecked.map((item) => item.value).join(", "));
  }
  if (decision.stopAttempt) {
    await api("resolve-stop", {}, {attempt: decision.stopAttempt, kind: decision.kind, ...values});
  } else await api("close", {}, {
    task: decision.task, fingerprint: decision.fingerprint, ...values,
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
  await taskList();
  if (!selected) return;
  await select(selected);
  const rememberedExec = JSON.parse(sessionStorage.getItem("adbl-exec") || "null");
  const remembered = JSON.parse(sessionStorage.getItem("adbl-run") || "null");
  const latest = report.attempts.at(-1);
  const lastRun = report.runs.at(-1);
  if (rememberedExec) await showExec(rememberedExec.task, rememberedExec.run);
  else if (lastRun?.status === "running") await showExec(selected, lastRun.id);
  else if (remembered) await showRun(remembered.task, remembered.attempt);
  else if (latest?.status === "running") await showRun(selected, latest.id);
}

async function poll() {
  try {
    // Some embedded browsers never send the dialog "close" event: a closed window must not keep polling.
    if (active && !$("run-dialog").open) {
      active = undefined;
      sessionStorage.removeItem("adbl-run");
    }
    if (execActive && !$("exec-dialog").open) {
      execActive = undefined;
      sessionStorage.removeItem("adbl-exec");
    }
    if (execActive) await pollExec();
    else if (active) await pollRun();
    else if (selected && !document.querySelector("dialog[open]")) await refresh();
  } catch (error) { message(error); }
  finally { setTimeout(poll, active || execActive ? 650 : 3500); }
}
perform(initialize).finally(() => setTimeout(poll, 650));
