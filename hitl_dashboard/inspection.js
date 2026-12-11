const byId = id => document.getElementById(id);
const memory = document.body.dataset.view === "memory";
const agentNames = {plan: "Plan Agent", code: "Code Agent", cicd: "CI/CD Agent",
  monitor: "Monitoring Agent", monitoring_agent: "Monitoring Agent"};
const nameOf = id => agentNames[id] || id;
const localTime = value => new Date(value).toLocaleString();
let data;

function add(parent, tag, value) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  parent.append(element);
  return element;
}

function panel(container, title) {
  const section = add(container, "section");
  section.className = "panel";
  add(section, "h2", title);
  return section;
}

function table(container, columns, rows) {
  if (!rows.length) {
    add(container, "p", "No recorded access for this selection.");
    return;
  }
  const scroll = add(container, "div");
  scroll.className = "scroll";
  const grid = add(scroll, "table");
  const headings = add(add(grid, "thead"), "tr");
  columns.forEach(value => add(headings, "th", value).scope = "col");
  const body = add(grid, "tbody");
  for (const row of rows) {
    const line = add(body, "tr");
    row.forEach(value => add(line, "td", value));
  }
}

function details(container, id, label, opened) {
  const item = add(container, "details");
  item.dataset.id = id;
  item.open = opened.has(id);
  add(item, "summary", label);
  return item;
}

function render() {
  if (!data) return;
  const selected = byId("agent").value;
  const matches = row => !selected || row.agent === selected;
  const container = byId("results");
  const opened = new Set([...container.querySelectorAll("details[open]")].map(row => row.dataset.id));
  container.replaceChildren();
  if (memory) {
    const counts = data.counts.filter(matches);
    const total = counts.reduce((sum, row) => sum + row.count, 0);
    const activity = panel(container, "Agent access");
    add(activity, "p", total + " accesses since the dashboard server started.");
    table(activity, ["Agent", "Operation", "Count"],
      counts.map(row => [nameOf(row.agent), row.operation, row.count]));
    const recent = panel(container, "Last 250 agent accesses");
    table(recent, ["Time", "Agent", "Operation", "Run ID", "Key", "Entries"],
      data.recent.filter(matches).map(row => [
        localTime(row.at), nameOf(row.agent), row.operation, row.run_id, row.key || "?", row.entries,
      ]));
    const context = panel(container, "Saved context");
    add(context, "p", data.backend + " ? Showing " + data.entries.length + " of " + data.total + " entries.");
    add(context, "p", "Expand an entry to view its key, version, last update, and stored value.")
      .className = "muted";
    for (const entry of data.entries) {
      const key = "agentops:run:" + entry.run_id + ":context:" + entry.agent_id + ":" + entry.key;
      const item = details(context, key, nameOf(entry.agent_id) + " ? " + entry.key + " ? "
        + localTime(entry.updated_at), opened);
      add(item, "p", key);
      add(item, "p", "Version " + entry.version);
      add(item, "pre", JSON.stringify(entry.value, null, 2));
    }
  } else {
    const logs = panel(container, "Recent agent requests");
    const records = data.filter(matches);
    if (!records.length) add(logs, "p", "No workflow activity for this selection yet.");
    for (const entry of records) {
      const state = entry.state === "running" && entry.elapsed >= 10
        ? "taking longer than expected" : entry.state;
      const item = details(logs, entry.id, nameOf(entry.agent) + " ? " + entry.operation + " ? "
        + state + " (" + entry.elapsed + "s)", opened);
      add(item, "p", localTime(entry.started_at) + " ? Run " + entry.run_id).className = "muted";
      add(item, "p", entry.reason);
      add(item, "h3", "Request");
      add(item, "pre", JSON.stringify(entry.request, null, 2));
      add(item, "h3", "Response");
      add(item, "pre", entry.response === null ? "Waiting for response." :
        JSON.stringify(entry.response, null, 2));
    }
  }
}

async function refresh() {
  const button = byId("refresh");
  if (button.disabled) return;
  button.disabled = true;
  try {
    const response = await fetch(memory ? "/api/memory" : "/api/agent-logs", {cache: "no-store"});
    if (!response.ok) throw new Error("Request failed (" + response.status + ").");
    data = await response.json();
    render();
    byId("status").textContent = "Updated " + new Date().toLocaleTimeString();
  } catch (error) {
    byId("status").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

byId(memory ? "memory-link" : "logs-link").setAttribute("aria-current", "page");
byId("heading").textContent = memory ? "Shared memory" : "Agent logs";
byId("description").textContent = memory
  ? "Inspect the current backend and agent reads, lists, and writes recorded in this server session."
  : "Inspect workflow requests, responses, decision reasons, and elapsed times.";
for (const id of ["plan", "code", "cicd", "monitor"]) {
  add(byId("agent"), "option", nameOf(id)).value = id;
}
byId("agent").addEventListener("change", render);
byId("refresh").addEventListener("click", refresh);
refresh();
if (!memory) setInterval(refresh, 2000);
