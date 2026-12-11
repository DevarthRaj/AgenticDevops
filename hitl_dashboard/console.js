const agentNames = {plan: "Plan Agent", code: "Code Agent", cicd: "CI/CD Agent",
    monitor: "Monitoring Agent"};
  const scopeNames = {a: "Track A", b: "Track B", c: "Track C", integrated: "Integrated"};
  const modeNames = {quality: "pytest + Ruff", live: "Live API check"};
  let operations = null;
  let checking = false;
  let pollingOperations = false;
  let renderedControls = "";

  function renderGates() {
    const selected = byId("gate-filter").value;
    let shown = 0;
    for (const card of cards.values()) {
      card.hidden = Boolean(selected && selected !== card.dataset.gate);
      if (!card.hidden) shown++;
    }
    byId("gate-empty").hidden = shown > 0;
    byId("gate-empty").textContent = selected
      ? "No pending reviews for this filter." : "No pending approvals or clarifications.";
  }

  function renderOperations() {
    const fleet = byId("fleet");
    fleet.replaceChildren();
    for (const [key, name] of Object.entries(agentNames)) {
      const [state, reason] = operations.agents[key];
      const card = add(fleet, "article", "");
      card.className = "card";
      add(card, "h3", name);
      add(card, "p", state).className = "status " + (state === "Wired" ? "completed" : "waiting");
      add(card, "p", reason).className = "muted";
    }
    const services = byId("services");
    services.replaceChildren();
    for (const [name, value] of Object.entries(operations.services)) {
      const row = add(services, "div", "");
      add(row, "dt", name);
      add(row, "dd", value);
    }
    const test = operations.test;
    const busy = checking || test?.state === "running";
    const fingerprint = JSON.stringify([busy, operations.test_targets, operations.test_config]);
    if (fingerprint !== renderedControls) {
      renderedControls = fingerprint;
      const controls = byId("test-controls");
      controls.replaceChildren();
      for (const [scope, label] of Object.entries(scopeNames)) {
        const card = add(controls, "section", "");
        card.className = "test-card";
        add(card, "h3", label);
        const targets = operations.test_targets.filter(target => target.scope === scope);
        for (const target of targets) {
          const button = add(card, "button", modeNames[target.mode]);
          button.disabled = busy;
          button.addEventListener("click", () => startTest(scope, target.mode));
          const info = add(card, "details", "");
          info.className = "info";
          add(info, "summary", modeNames[target.mode] + " info");
          const explanation = [
            operations.test_config[target.mode],
            target.reason,
            scope === "integrated" && target.mode === "quality"
              ? "Runs the full repository suite, including the standalone workflow tests." : null,
          ].filter(Boolean).join(" ");
          info.title = explanation;
          add(info, "span", explanation);
        }
      }
    }
    const result = byId("test-result");
    const resultKey = JSON.stringify(test);
    if (result.dataset.key === resultKey) return;
    result.dataset.key = resultKey;
    result.replaceChildren();
    if (!test) return;
    add(result, "h3", scopeNames[test.scope] + " ? " + modeNames[test.mode] + " ? "
      + test.state + " (" + test.elapsed + "s)");
    for (const step of test.steps) {
      add(result, "p", step.name + " ? " + step.state);
      if (step.output) add(result, "pre", step.output);
      else if (step.state === "running") add(result, "p", "Waiting for this check to finish.");
    }
  }

  async function startTest(scope, mode) {
    checking = true;
    byId("test-message").textContent = "Starting test run.";
    renderOperations();
    try {
      await api("/api/test-runs", {scope, mode});
      byId("test-message").textContent = "";
    } catch (error) {
      byId("test-message").textContent = error.message;
    } finally {
      checking = false;
      await refreshOperations();
    }
  }

  async function refreshOperations() {
    if (pollingOperations) return;
    pollingOperations = true;
    try {
      operations = await api("/api/operations");
      renderOperations();
      byId("connection").textContent = "Orchestrator connected";
      byId("connection").className = "status completed";
    } catch (error) {
      byId("connection").textContent = "Dashboard update failed: " + error.message;
      byId("connection").className = "status failed";
    } finally {
      pollingOperations = false;
    }
  }

  byId("clear-sqlite").addEventListener("click", async event => {
    const button = event.currentTarget;
    const status = byId("sqlite-result");
    if (starting || working.size) {
      status.textContent = "Wait for the current workflow operation to finish.";
      return;
    }
    if (!window.confirm("Delete all local runs, approvals, and checkpoints? This cannot be undone.")) return;
    button.disabled = true;
    status.textContent = "Clearing SQLite history.";
    try {
      await api("/api/sqlite/clear", {});
      revision++;
      runsById.clear();
      renderRuns();
      status.textContent = "SQLite history cleared.";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });

  byId("gate-filter").addEventListener("change", renderGates);
  refreshOperations();
  setInterval(refreshOperations, 2000);
