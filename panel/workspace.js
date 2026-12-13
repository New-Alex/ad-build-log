"use strict";

const workspace = (() => {
  const labels = ["Executor", "Reviewer", "Panel check", "Comparison and arbiter"];
  const media = matchMedia("(max-width: 760px)");
  let view, chosen = 0;
  let layout = Number(localStorage.getItem("adbl-layout")) || 2;
  if (![2, 3, 4].includes(layout)) layout = 2;
  const readWidths = () => {
    try {
      const value = JSON.parse(localStorage.getItem("adbl-widths-" + layout));
      if (Array.isArray(value) && value.length === layout && value.every(weight => Number.isFinite(weight) && weight >= .2)) return value;
    } catch {}
    return Array(layout).fill(1);
  };

  function stop() {
    if (view) {
      view.source?.close();
      clearTimeout(view.workTimer);
      clearTimeout(view.pollTimer);
      view = undefined;
    }
    document.body.classList.remove("workspace-open");
  }

  function add(tag, content, text, className) {
    const item = node(tag, text, className);
    content.append(item);
    return item;
  }

  function choose(index) {
    chosen = index;
    if (!view) return;
    for (const [i, pane] of view.panes.entries()) {
      pane.hidden = i >= layout || (media.matches && i !== chosen);
      view.mobile[i].hidden = i >= layout;
      view.mobile[i].setAttribute("aria-selected", String(i === chosen));
      view.mobile[i].tabIndex = i === chosen ? 0 : -1;
    }
    for (const [i, separator] of view.separators.entries()) separator.hidden = i >= layout - 1 || media.matches;
  }

  function size(weights) {
    if (!view) return;
    view.weights = weights;
    view.grid.style.gridTemplateColumns = weights.map(w => "minmax(0," + w + "fr)").join(" .45rem ");
  }

  function resize(handle, index) {
    handle.addEventListener("pointerdown", event => {
      const start = event.clientX;
      const baseline = [...view.weights], total = baseline.reduce((a, b) => a + b, 0);
      handle.setPointerCapture(event.pointerId);
      function move(update) {
        const change = (update.clientX - start) * total / view.grid.clientWidth;
        adjust(index, change, baseline);
      }
      function done() {
        handle.removeEventListener("pointermove", move);
        saveWidths();
      }
      handle.addEventListener("pointermove", move);
      handle.addEventListener("lostpointercapture", done, {once: true});
    });
    handle.onkeydown = event => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      adjust(index, event.key === "ArrowLeft" ? -.08 : .08, [...view.weights]);
      saveWidths();
    };
  }

  function adjust(index, change, original) {
    const bounded = Math.min(original[index + 1] - .22, Math.max(.22 - original[index], change));
    original[index] += bounded;
    original[index + 1] -= bounded;
    size(original);
  }

  function saveWidths() {
    if (view) localStorage.setItem("adbl-widths-" + layout, JSON.stringify(view.weights));
  }

  function showLayout(amount) {
    layout = amount;
    localStorage.setItem("adbl-layout", String(layout));
    for (const item of view.choices) item.setAttribute("aria-pressed", String(Number(item.dataset.panes) === layout));
    size(readWidths());
    choose(Math.min(chosen, layout - 1));
  }

  function mount(container, report) {
    if (view?.task === report.task.id && container.contains(view.root)) return;
    stop();
    document.body.classList.add("workspace-open");
    container.replaceChildren();
    const root = add("section", container, undefined, "workspace");
    const controls = add("div", root, undefined, "actions work-controls");
    const grid = add("div", root, undefined, "work-grid");
    const mobile = node("div", undefined, "work-mobile");
    mobile.setAttribute("role", "tablist");
    mobile.setAttribute("aria-label", "Workspace panes");
    root.insertBefore(mobile, grid);
    const state = {task: report.task.id, fingerprint: report.fingerprint, root, grid, panes: [], mobile: [],
                   separators: [], choices: [], changes: new Map(), runLogs: new Map(), cursor: 0,
                   minCursor: 0, files: report.files, layout: undefined, live: false, report,
                   tabIndicator: new Map()};
    view = state;
    for (const amount of [2, 3, 4]) {
      const item = button(amount + " panes", () => showLayout(amount));
      item.dataset.panes = amount;
      controls.append(item);
      state.choices.push(item);
    }
    controls.append(button("Keyboard shortcuts", () => $("shortcuts-dialog").showModal(), "link"));
    state.connection = add("span", controls, "Connecting…", "work-connection");
    state.connection.setAttribute("aria-live", "polite");
    for (const [i, name] of labels.entries()) {
      if (i) {
        const handle = add("div", grid, undefined, "work-divider");
        handle.tabIndex = 0;
        handle.setAttribute("role", "separator");
        handle.setAttribute("aria-orientation", "vertical");
        handle.setAttribute("aria-label", "Resize " + labels[i - 1] + " and " + name);
        resize(handle, i - 1);
        state.separators.push(handle);
      }
      const pane = add("section", grid, undefined, "work-pane");
      pane.id = "work-pane-" + i;
      pane.setAttribute("aria-label", name);
      add("h3", pane, name);
      state.panes.push(pane);
      const item = button(name, () => choose(i));
      item.id = "work-mobile-" + i;
      item.setAttribute("role", "tab");
      item.setAttribute("aria-controls", pane.id);
      item.onkeydown = event => {
        if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
        event.preventDefault();
        const adjacent = (i + (event.key === "ArrowLeft" ? -1 : 1) + layout) % layout;
        choose(adjacent);
        state.mobile[adjacent].focus();
      };
      mobile.append(item);
      state.mobile.push(item);
    }
    state.execRuns = add("div", state.panes[0]);
    add("h4", state.panes[0], "Git diff");
    const fileLabel = add("label", state.panes[0], "Changed file");
    state.file = add("select", fileLabel);
    state.file.onchange = () => perform(() => showDiff(state, state.file.value));
    state.diff = add("div", state.panes[0], undefined, "work-diff");
    state.reviewRuns = add("div", state.panes[1]);
    state.findings = add("div", state.panes[1]);
    state.checks = add("div", state.panes[2]);
    state.arbiter = add("div", state.panes[3]);
    state.variants = add("div", state.panes[3]);
    showLayout(layout);
    perform(() => start(state));
  }

  async function start(state) {
    const {cursor} = await api("work/cursor", {task: state.task});
    if (view !== state) return;
    state.cursor = cursor;
    await updateCheck(state);
    await Promise.all([updateRuns(state), updateReview(state), updateVariants(state)]);
    if (view !== state) return;
    if (!window.EventSource) return fallback(state);
    const url = new URL("/api/events", location.origin);
    url.searchParams.set("task", state.task);
    url.searchParams.set("after", String(cursor));
    state.source = new EventSource(url);
    state.source.onopen = () => {
      state.live = true;
      state.connection.textContent = "Live";
    };
    state.source.onerror = () => fallback(state);
    state.source.addEventListener("change", event => queue(state, JSON.parse(event.data)));
  }

  function fallback(state) {
    if (view !== state) return;
    state.source?.close();
    state.source = undefined;
    state.live = false;
    state.connection.textContent = "Polling";
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(async () => {
      try {
        const rows = await api("work/changes", {task: state.task, after: state.cursor});
        rows.forEach(row => queue(state, row));
        if (!rows.length && Date.now() - (state.lastCheck || 0) > 2700) await updateCheck(state);
      } catch (error) {
        if (view === state) message(error);
      } finally {
        if (view === state) fallback(state);
      }
    }, 650);
  }

  function queue(state, event) {
    if (view !== state || !Number.isInteger(event.seq) || event.seq <= state.cursor) return;
    state.cursor = event.seq;
    state.changes.set(event.section, event);
    if (state.workTimer) return;
    state.workTimer = setTimeout(() => perform(() => flush(state)), 22);
  }

  async function flush(state) {
    if (view !== state) return;
    state.workTimer = undefined;
    const events = new Map(state.changes);
    state.changes.clear();
    if (events.has("check")) await updateCheck(state);
    await Promise.all([
      events.has("run") && updateRuns(state),
      (events.has("review") || events.has("check")) && updateReview(state),
      events.has("variant") && updateVariants(state),
    ]);
    if (view === state) {
      for (const event of events.values()) {
        state.root.dispatchEvent(new CustomEvent("build-log-rendered", {bubbles: true, detail: event}));
      }
    }
  }

  function selectFiles(state, files) {
    const current = state.file.value;
    if (JSON.stringify(state.diffFiles) === JSON.stringify(files)) return;
    state.diffFiles = files;
    state.file.replaceChildren(...files.map(file => new Option(file, file)));
    if (files.includes(current)) state.file.value = current;
    if (state.file.value) perform(() => showDiff(state, state.file.value));
    else state.diff.replaceChildren(node("p", "No changed files"));
  }

  async function showDiff(state, file, reference) {
    if (!file) return;
    const data = await api("file", {task: state.task, file});
    if (view !== state || state.file.value !== file) return;
    const lines = node("div");
    let previous = 0, current = 0, inHunk = false;
    for (const text of data.diff.split("\n")) {
      const found = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(text);
      const entry = add("div", lines, undefined, "diff-row");
      if (found) {
        [previous, current] = found.slice(1).map(Number);
        inHunk = true;
      }
      const prefix = text[0];
      const source = !found && inHunk && [" ", "-", "+"].includes(prefix);
      const oldLine = source && prefix !== "+" ? previous++ : "";
      const newLine = source && prefix !== "-" ? current++ : "";
      add("span", entry, oldLine);
      add("span", entry, newLine);
      add("code", entry, text);
      entry.dataset.old = oldLine;
      entry.dataset.new = newLine;
      if (source && prefix !== " ") entry.dataset.change = prefix;
      const marker = state.refs?.find(item => item.file === file && item.line === (item.side === "old" ? oldLine : newLine));
      if (marker) {
        entry.dataset.finding = "true";
        entry.setAttribute("aria-label", "Review finding at this line");
      }
    }
    state.diff.replaceChildren(lines);
    if (reference) {
      const line = [...lines.children].find(row => Number(row.dataset[reference.side]) === reference.line);
      if (!line) {
        add("p", state.diff, "The referenced line is outside the current diff.");
        return;
      }
      line.classList.add("diff-focused");
      line.tabIndex = -1;
      line.scrollIntoView({block: "center"});
      line.focus({preventScroll: true});
    }
  }

  async function updateRuns(state) {
    if (state.runBusy) {
      state.runsDirty = true;
      return state.runBusy;
    }
    async function render() {
      const data = await api("work/run", {task: state.task});
      const runs = data.runs.filter(run => run.role !== "arbiter").slice(0, 8);
      const logs = await Promise.all(runs.map(async run => {
        const old = state.runLogs.get(run.id) || [];
        const cursor = old.at(-1)?.seq || 0;
        const next = await api("work/log", {task: state.task, run: run.id, after: cursor});
        const combined = [...old, ...next].slice(-60);
        state.runLogs.set(run.id, combined);
        return [run, combined];
      }));
      if (view !== state) return;
      for (const [role, container] of [["executor", state.execRuns], ["reviewer", state.reviewRuns]]) {
        const box = node("div");
        for (const [run, events] of logs.filter(([run]) => run.role === role)) {
          const article = add("article", box, undefined, "work-run");
          add("h4", article, run.executor + " #" + run.id + " · " + runLabel(run.status));
          const usage = run.live?.usage || run.usage;
          if (usage) add("p", article, usageText(usage));
          const items = add("ol", article, undefined, "work-log");
          for (const event of events.slice(-12)) add("li", items, event.text);
        }
        const cost = data.roles.find(row => row.group === role)?.observed_usage;
        if (cost) add("p", box, "Recorded cost · " + (formatCharges(cost.amounts) || "Not reported"));
        if (!box.childElementCount) add("p", box, "No " + role + " log attached");
        container.replaceChildren(box);
      }
      state.arbiterCost = data.roles.find(row => row.group === "arbiter")?.observed_usage;
      if (state.arbiterSummary) state.arbiterSummary.textContent = state.arbiterCost ? (formatCharges(state.arbiterCost.amounts) || "Cost not reported") : "";
    }
    state.runBusy = render().finally(() => { state.runBusy = undefined; });
    await state.runBusy;
    if (state.runsDirty && view === state) {
      state.runsDirty = false;
      await updateRuns(state);
    }
  }

  async function updateCheck(state) {
    const result = await api("work/check", {task: state.task});
    if (view !== state) return;
    const changed = state.fingerprint !== result.fingerprint;
    state.lastCheck = Date.now();
    state.fingerprint = result.fingerprint;
    selectFiles(state, result.files);
    const body = node("div");
    add("p", body, result.attempt ? (result.attempt.outcome || attemptLabel(result.attempt)) : "Check not run");
    for (const item of result.criteria) {
      const row = add("article", body, undefined, "entry");
      add("h4", row, item.id + " · " + item.label);
      add("p", row, item.state, item.state);
      if (item.reason) add("p", row, item.reason);
      if (item.proof) row.append(proofEvidence(item.proof));
    }
    state.checks.replaceChildren(body);
    if (changed) await updateReview(state);
  }

  async function updateReview(state) {
    const data = await api("work/review", {task: state.task, fingerprint: state.fingerprint});
    if (view !== state) return;
    state.refs = data.messages.flatMap(row => row.current && row.kind === "finding" ? row.detail.references : []);
    const reviewer = node("div"), arbiter = node("div");
    add("h4", reviewer, "Findings and decisions");
    if (data.waiting.message) add("p", reviewer, data.waiting.message, "protected");
    for (const [criterion, rounds] of Object.entries(data.waiting.rounds)) add("p", reviewer, criterion + " · " + rounds + " review rounds");
    add("h4", arbiter, "Arbiter");
    state.arbiterSummary = add("p", arbiter, state.arbiterCost ? (formatCharges(state.arbiterCost.amounts) || "Cost not reported") : "");
    for (const row of [...data.messages].reverse()) {
      if (row.kind === "check" || row.kind === "evidence") continue;
      const parent = row.role === "arbiter" ? arbiter : reviewer;
      const entry = add("article", parent, undefined, "entry");
      add("p", entry, row.kind + (row.criterion ? " · " + row.criterion : "") +
        (row.detail.verdict ? " · " + row.detail.verdict : "") +
        (row.detail.severity ? " · " + row.detail.severity : "") + (row.current ? "" : " · earlier revision"));
      add("p", entry, row.client + " · " + row.model + " · " + row.role + " · declared by agent", "work-meta");
      add("p", entry, row.detail.body);
      if (row.detail.reproduction && row.detail.reproduction !== row.detail.body)
        add("p", entry, row.detail.reproduction);
      for (const reference of row.detail.references || []) {
        if (reference.test) add("p", entry, reference.test);
        if (reference.file && row.current && state.diffFiles?.includes(reference.file)) {
          entry.append(button(reference.file + ":" + reference.line, async () => {
            choose(0);
            state.file.value = reference.file;
            await showDiff(state, reference.file, reference);
          }, "link"));
        }
      }
    }
    if (reviewer.childElementCount === 1) add("p", reviewer, "No review messages");
    state.findings.replaceChildren(reviewer);
    state.arbiter.replaceChildren(arbiter);
    state.mobile[1].textContent = "Reviewer" + (data.messages.length ? " (" + data.messages.length + ")" : "");
    for (const line of state.diff.querySelectorAll(".diff-row")) {
      const active = state.refs.some(ref => ref.file === state.file.value && ref.line === Number(line.dataset[ref.side]));
      if (active) {
        line.dataset.finding = "true";
        line.setAttribute("aria-label", "Review finding at this line");
      } else {
        delete line.dataset.finding;
        line.removeAttribute("aria-label");
      }
    }
  }

  async function updateVariants(state) {
    const variants = await api("work/variant", {task: state.task});
    if (view !== state) return;
    const body = node("div");
    add("h4", body, "Compare two revisions");
    const capture = add("form", body);
    const label = add("label", capture, "Revision label");
    const name = add("input", label);
    name.required = true;
    name.maxLength = 100;
    add("button", capture, "Save checked revision");
    capture.onsubmit = event => {
      event.preventDefault();
      perform(async () => {
        await api("work/variant", {}, {task: state.task, fingerprint: state.fingerprint, label: name.value});
        await updateVariants(state);
      });
    };
    if (variants.length < 2) {
      add("p", body, "Save checks from two revisions of this card to compare them.");
    } else {
      const prior = state.variantChoices || [variants[0].id, variants[1].id];
      const left = add("select", add("label", body, "First revision"));
      const right = add("select", add("label", body, "Second revision"));
      for (const [index, select] of [left, right].entries()) {
        select.replaceChildren(...variants.map(item => new Option(item.label + " · " + item.fingerprint.slice(0, 8), item.id)));
        select.value = String(prior[index]);
        if (!select.value) select.selectedIndex = index;
      }
      const comparison = add("div", body, undefined, "table-scroll");
      function compare() {
        state.variantChoices = [Number(left.value), Number(right.value)];
        comparison.replaceChildren();
        if (left.value === right.value) {
          add("p", comparison, "Select two different revisions");
          return;
        }
        const chosen = state.variantChoices.map(id => variants.find(item => item.id === id));
        const table = add("table", comparison, undefined, "work-comparison");
        const head = add("tr", add("thead", table));
        add("th", head, "Measure");
        chosen.forEach(item => add("th", head, item.label));
        const body = add("tbody", table);
        for (const [label, show] of [
          ["Confirmed", data => data.confirmed.length + " / " + data.criteria],
          ["Test proof", data => data.proof.map(item => item.criterion + " " + (item.caught ?? "—") + " / " + (item.valid_mutations ?? "—")).join(", ") || "Not run"],
          ["Cost", data => data.usage.map(row => row.group + " " + (formatCharges(row.observed_usage.amounts) || "not reported")).join(", ") || "Not reported"],
          ["Tokens", data => data.usage.map(row => row.group + " " + usageText(row.observed_usage.tokens)).join(", ") || "Not reported"],
          ["Owner steps", data => String(data.manual_steps)],
          ["Review needed", data => data.reasons.map(item => item.criterion + " " + item.reason).join(". ") || "None"],
        ]) {
          const row = add("tr", body);
          add("th", row, label).scope = "row";
          chosen.forEach(item => add("td", row, show(item.detail)));
        }
      }
      left.onchange = right.onchange = compare;
      compare();
    }
    state.variants.replaceChildren(body);
  }

  function tick(report) {
    if (view?.task !== report.task.id || view.fingerprint === report.fingerprint) return;
    const state = view;
    perform(() => updateCheck(state));
  }

  media.addEventListener("change", () => choose(chosen));
  return {mount, stop, tick};
})();

const setTheme = choice => {
  document.documentElement.dataset.theme = choice;
  localStorage.setItem("adbl-theme", choice);
  $("theme").textContent = choice === "light" ? "Dark theme" : "Light theme";
};
setTheme(localStorage.getItem("adbl-theme") === "light" ? "light" : "dark");
$("theme").onclick = () => setTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
$("close-shortcuts").onclick = () => $("shortcuts-dialog").close();

document.addEventListener("keydown", event => {
  if (event.ctrlKey || event.altKey || event.metaKey || event.repeat || event.target.closest("input, textarea, select, [contenteditable], dialog")) return;
  if (event.key === "?") {
    $("shortcuts-dialog").showModal();
  } else if (event.key === "c" && selected && !$("check").disabled) {
    $("check").click();
  } else if (event.key === "j" || event.key === "k") {
    const cards = [...$("tasks").querySelectorAll("button[data-task]")];
    const index = cards.findIndex(card => card.dataset.task === selected);
    cards[index + (event.key === "j" ? 1 : -1)]?.click();
  } else return;
  event.preventDefault();
});
