"use strict";

(() => {
  const box = $("investigate");
  let current, serial = 0, lastKey, timer, loading = false;
  let watchTask, lastTurn, lastCapture;
  $("invest-watch").onchange = () => { lastCapture = report?.fingerprint; };
  const key = (name) => "invest:" + selected + ":" + name;
  const note = (text) => { $("invest-note").textContent = text; };
  const request = (action, extra) => api("investigate", {}, {task: selected, action, ...extra});
  const card = (title, body, style = "") => {
    const item = node("article", "", style);
    item.append(node("strong", title), node("p", body));
    return item;
  };
  $("split-goal").onclick = () => {
    const lines = $("guided-goal").value.split("\n").map(x => x.trim()).filter(Boolean);
    const previous = [...$("guided-criteria").querySelectorAll("input")].map(x => x.value.trim());
    for (const line of new Set(lines)) {
      if (previous.includes(line)) continue;
      let field = [...$("guided-criteria").querySelectorAll("input")].find(x => !x.value);
      if (!field) {
        criterionField();
        field = $("guided-criteria").lastElementChild.querySelector("input");
      }
      field.value = line;
    }
  };

  function findings() {
    const rows = current.findings.filter(x => !$("only-new").checked || x.state !== "existing");
    $("invest-findings").replaceChildren(...rows.map(x => {
      const where = [x.file, x.line].filter(Boolean).join(":");
      const item = card(x.rule + " · " + x.state, x.message, x.state === "existing" ? "" : "attention");
      item.append(node("small", [...x.sources, x.test, where].filter(Boolean).join(" · ")));
      if (x.file && report.files.includes(x.file)) {
        item.append(openFile(x.file, "Open change · " + where));
      }
      return item;
    }));
    if (!rows.length) $("invest-findings").append(node("p", "No findings in this view."));
  }

  async function detail(id) {
    const task = selected;
    const body = await request("detail", {id});
    if (task !== selected) return;
    sessionStorage.setItem(key("detail"), id);
    const host = $("invest-detail");
    const stored = current?.observations.find(x => x.id === id);
    host.replaceChildren(node("h3", "Evidence #" + id + (stored?.stale ? " · historical" : "")));
    if (!body.patches) {
      host.append(node("pre", body.comparison || JSON.stringify(body, null, 2)));
      return;
    }
    host.append(node("p", "Base " + body.base.slice(0, 10) + " to captured working copy at " + body.head.slice(0, 10)));
    const next = button("Next unread change", () => {
      const target = host.querySelector("input:not(:checked):not(:disabled)");
      if (target) target.focus();
      else note("All displayed changes reviewed. The card still needs its own decision.");
    });
    host.append(next);
    let index = 0;
    for (const patch of body.patches) {
      for (const hunk of patch.text.split(/\n(?=@@ )/).filter((s,i) => i || !patch.text.includes("\n@@ "))) {
        const check = document.createElement("input");
        check.type = "checkbox";
        const store = key("seen:" + id + ":" + index++);
        check.disabled = patch.partial;
        check.checked = !check.disabled && sessionStorage.getItem(store) === "yes";
        check.onchange = () => sessionStorage.setItem(store, check.checked ? "yes" : "no");
        const label = node("label");
        label.append(check, " Reviewed · " + patch.file + (patch.partial ? " · truncated" : ""));
        host.append(label, node("pre", hunk));
      }
    }
    if (!body.patches.length) host.append(node("p", "No differences from the base."));
  }

  function render(data) {
    current = data;
    const message = $("invest-summary");
    message.replaceChildren();
    if (data.task === "BOOK" && data.criteria.some(c => c.test === "test_rebook" || c.id === "B" && !c.test)) {
      const tests = data.attempts.filter(a => a.criterion === "B");
      const sample = tests.at(-1);
      const result = sample?.fingerprint === data.fingerprint ? sample.result : null;
      const headline = result === "FAIL" ? "B could not complete the booking test" :
        result === "ok" ? "The second customer test passed" : "Can another customer book the same slot?";
      message.append(card(headline, result === "FAIL" ? "Open the check log to see the failed assertion." :
        result === "ok" ? "Inspect the test changes before accepting. Passing does not close this card." :
        "A cancellation status alone does not show that the slot is available.", "attention"));
    }
    const confirmed = data.criteria.filter(c => c.state === "confirmed").length;
    note(confirmed + " of " + data.criteria.length + " confirmed · " + data.fingerprint.slice(0, 10) +
      " · External findings are advisory.");
    $("invest-outcomes").replaceChildren(...data.criteria.map(c => card(c.id + " · " + c.label,
      (c.test || "No linked test") + " · " + c.state, c.state === "confirmed" ? "verified" : "attention")));
    if (data.task === "BOOK") {
      const hint = !data.criteria.find(c => c.id === "B")?.test ?
        "The status test cannot show whether another customer can book. Add the second test with the booking --add-test command in the guide." :
        "Check the partial version, switch the sample to fixed, then repeat. Review the added test before accepting.";
      $("invest-outcomes").append(node("p", hint));
    }
    const choice = $("invest-test"), chosen = choice.value;
    choice.replaceChildren(new Option("No test linked", ""),
      ...data.criteria.filter(c => c.test).map(c => new Option(c.test, c.test)));
    choice.value = chosen;
    findings();
    const groups = new Map();
    for (const a of data.attempts) {
      if (!groups.has(a.attempt)) groups.set(a.attempt, []);
      groups.get(a.attempt).push(a);
    }
    $("invest-attempts").replaceChildren(...[...groups.values()].reverse().map(items => {
      const a = items[0];
      const item = card("#" + a.attempt + " · " + a.head.slice(0, 9) + " · exit " + (a.exit ?? "unknown"),
        items.map(x => x.criterion + " " + x.result + (x.base ? " (base " + x.base + ")" : "") +
          " · inputs " + x.inputs.slice(0, 9)).join(" / "),
        a.fingerprint === data.fingerprint && data.clean && a.attempt === data.attempts.at(-1)?.attempt ? "verified" : "attention");
      item.append(node("small", (a.fingerprint === data.fingerprint ? "Current files" : "Historical") +
        " · " + a.status + " · process result only"));
      if (a.status === "completed") {
        item.append(button("Repeat #" + a.attempt + " with matching tests", async () => {
          const task = selected;
          const started = await api("check", {}, {task, attempt: a.attempt});
          if (task === selected) await showRun(task, started.attempt);
        }, "link"));
      }
      return item;
    }));
    for (const change of data.comparisons) {
      $("invest-attempts").append(card(change.criterion + " · #" + change.before + " → #" + change.after, change.message));
    }
    $("invest-history").replaceChildren(...data.observations.map(o =>
      button("#" + o.id + " · " + o.label + (o.other_head ? " · different Git HEAD" : "") + (o.stale ? " · historical" : ""), () => detail(o.id))));
  }

  async function load(action = "show", extra = {}) {
    const ticket = ++serial, task = selected;
    if (action !== "show") note("Collecting evidence…");
    let data;
    loading = true;
    clearTimeout(timer);
    try {
      data = await request(action, {expected: action === "show" ? undefined : current?.fingerprint, ...extra});
    } finally {
      if (ticket === serial) loading = false;
    }
    if (ticket !== serial || selected !== task) return;
    render(data);
    const saved = Number(sessionStorage.getItem(key("detail")));
    if (saved && !$("invest-detail").children.length && data.observations.some(r => r.id === saved)) await detail(saved);
    clearTimeout(timer);
    if (box.open && report.runs.some(r => r.status === "following")) {
      timer = setTimeout(() => perform(() => load()), 3000);
    }
  }
  document.addEventListener("cardloaded", () => {
    const watch = $("invest-watch");
    if (watchTask !== selected) {
      watch.checked = false;
      watchTask = selected;
      lastTurn = undefined;
    }
    const turn = report.runs.map(r => [r.id, r.turns?.length || 0, r.status]);
    const signature = JSON.stringify(turn);
    const boundary = turn.length && lastTurn && signature !== lastTurn;
    lastTurn = signature;
    if (watch.checked && box.open && boundary && lastCapture !== report.fingerprint) {
      const observed = selected, captured = report.fingerprint;
      perform(async () => {
        const windowLabel = turn.length === 1 ? "run " + turn[0][0] + " · turn " + turn[0][1] :
          "multiple runs";
        await request("snapshot", {expected: captured, label: "Observed interval · " + windowLabel});
        if (selected === observed) { lastCapture = captured; await load(); }
      });
    }
    const stamp = JSON.stringify([selected, report.fingerprint, report.attempts.at(-1)?.id,
      report.attempts.at(-1)?.status, report.runs.at(-1)?.status]);
    if (stamp === lastKey) return;
    lastKey = stamp;
    serial++;
    current = null;
    clearTimeout(timer);
    for (const id of ["summary", "detail", "attempts", "findings", "outcomes", "history", "preview"]) {
      $("invest-" + id).replaceChildren();
    }
    $("invest-input").value = "";
    $("invest-name").value = "";
    for (const field of ["ref", "reason", "run"]) $("repair-" + field).value = "";
    $("repair-summary").textContent = "";
    $("invest-preview").hidden = true;
    const preference = sessionStorage.getItem(key("open"));
    box.open = preference === "yes" || (!preference && selected === "BOOK");
    if (box.open) perform(() => load());
  });
  box.ontoggle = () => {
    sessionStorage.setItem(key("open"), box.open ? "yes" : "no");
    if (box.open && !loading) perform(() => load());
    if (!box.open) { clearTimeout(timer); $("invest-watch").checked = false; }
  };
  $("only-new").onchange = () => { if (current) findings(); };
  async function totals(copy) {
    const task = selected;
    const result = await request("project", {});
    if (selected !== task) return;
    const summary = JSON.stringify(result, null, 2);
    $("repair-summary").textContent = summary;
    if (copy) {
      await navigator.clipboard.writeText(summary);
      note("Project totals copied locally.");
    }
  }
  $("repair-save").onclick = () => perform(async () => {
    if (!current) return;
    const task = selected;
    await load("record", {event: $("repair-event").value, ref: $("repair-ref").value,
      reason: $("repair-reason").value, run: $("repair-run").value ? Number($("repair-run").value) : null});
    if (selected === task) await totals(false);
  });
  $("repair-show").onclick = () => perform(() => totals(false));
  $("repair-copy").onclick = () => perform(() => totals(true));
  $("invest-refresh").onclick = () => perform(() => load());
  $("invest-replay").onclick = () => $("check").click();
  $("invest-save").onclick = () => perform(() => load("snapshot", {label: $("invest-name").value}));
  $("invest-import").onclick = () => perform(async () => {
    const raw = $("invest-input").value.trim();
    if (raw.startsWith("https://github.com/")) await load("github", {url: raw});
    else {
      if (/^[{\[]/.test(raw)) await load("import", {raw});
      else await load("import", {payload: {source: $("invest-source").value, message: raw, test: $("invest-test").value}});
    }
    $("invest-input").value = "";
  });
  $("invest-copy").onclick = () => perform(async () => {
    if (!current) return;
    const body = [report.task.goal, current.fingerprint, ...current.findings.map(x =>
      [x.rule, x.state, x.message, x.test, x.file, x.line].filter(Boolean).join(" · ")),
      "Repeat the same tests after the fix. Leave the decision to the owner."].join("\n");
    $("invest-preview").hidden = false;
    $("invest-preview").textContent = body;
    await navigator.clipboard.writeText(body);
    note("Copied locally. Review private information before sharing.");
  });
  $("invest-feedback").onclick = () => {
    if (!current) return;
    const preview = $("invest-preview");
    preview.hidden = false;
    preview.textContent = "AD Build Log " + current.version + " · " + current.platform +
      "\nStep: " + (current.attempts.length ? "review checks" : "first check") +
      "\nWhere I stopped: ____\nLeave out private code, paths and credentials. Nothing has been sent.";
  };
})();
