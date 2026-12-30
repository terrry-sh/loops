"use strict";

const $ = selector => document.querySelector(selector);
const token = location.hash.slice(1) || sessionStorage.getItem("vega-settings");
if (token) sessionStorage.setItem("vega-settings", token);
history.replaceState(null, "", "/");

const rows = new Map();
const groups = new Map();
const filters = new Map();
let saved = new Set();
let filter = "All tools";
let busy = false;

async function request(path, method = "GET", body) {
  const response = await fetch("/api/" + path, {
    method,
    headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (response.status === 401) throw new Error("Open the private link printed by vega-punk config.");
  if (!response.ok) throw new Error(await response.text());
  return response;
}

function selected() {
  return Array.from(rows.keys()).filter(name => rows.get(name).input.checked);
}

function dirty() {
  return Array.from(rows).some(([name, {input}]) => input.checked !== saved.has(name));
}

function refresh(message, error = false) {
  const query = $("input[type=search]").value.toLowerCase().trim();
  const counts = new Map();
  const visible = new Set();
  const enabled = selected().length;
  for (const {tool, row, input} of rows.values()) {
    input.disabled = busy || tool.required;
    const matches = filter === "All tools" || filter === tool.group;
    row.hidden = !matches || !(tool.name + " " + tool.description).toLowerCase().includes(query);
    if (!row.hidden) visible.add(tool.group);
    if (input.checked) counts.set(tool.group, (counts.get(tool.group) || 0) + 1);
  }
  for (const [name, group] of groups) group.hidden = !visible.has(name);
  counts.set("All tools", enabled);
  for (const [name, button] of filters) {
    button.setAttribute("aria-pressed", String(filter === name));
    button.querySelector("span").textContent = counts.get(name) || 0;
  }
  $("#empty").hidden = visible.size !== 0;
  $("#count").textContent = enabled + " of " + rows.size + " enabled";
  $("#save").disabled = $("#undo").disabled = busy || !dirty();
  $("#done").disabled = busy;
  $("#reset").disabled = busy || enabled === 1;
  $("#all").disabled = busy || enabled === rows.size;
  if (message !== undefined) {
    $("#feedback").classList.toggle("error", error);
    $("#feedback").textContent = message || (dirty() ? "Unsaved changes" : "Applies on next launch");
  }
}

function setSelection(names) {
  for (const [name, {input}] of rows) input.checked = names.has(name);
  refresh("");
}

function addFilter(name) {
  const button = document.createElement("button");
  button.append(name, document.createElement("span"));
  button.onclick = () => {
    filter = name;
    $("input[type=search]").value = "";
    refresh();
    window.scrollTo(0, 0);
  };
  filters.set(name, button);
  $("nav").append(button);
}

function addTool(tool) {
  if (!groups.has(tool.group)) {
    const group = document.createElement("div");
    const title = document.createElement("h2");
    title.textContent = tool.group;
    const list = document.createElement("div");
    list.className = "group";
    group.append(title, list);
    $("#list").append(group);
    groups.set(tool.group, group);
    addFilter(tool.group);
  }
  const row = $("#row").content.firstElementChild.cloneNode(true);
  row.querySelector("code").textContent = tool.name;
  row.querySelector(".detail span").textContent = tool.description;
  row.querySelector(".required").hidden = !tool.required;
  const input = row.querySelector("input");
  input.setAttribute("aria-label", tool.name);
  input.onchange = () => refresh("");
  rows.set(tool.name, { tool, row, input });
  groups.get(tool.group).querySelector(".group").append(row);
}

async function start() {
  const {tools, enabled} = await (await request("tools")).json();
  saved = new Set(enabled);
  addFilter("All tools");
  tools.forEach(addTool);
  setSelection(saved);
  $("#loading").hidden = true;
  $("#editor").hidden = $("footer").hidden = false;
}

$("input[type=search]").oninput = () => refresh();
$("#reset").onclick = () => setSelection(new Set(["bash"]));
$("#all").onclick = () => setSelection(new Set(rows.keys()));
$("#undo").onclick = () => setSelection(saved);
$("#save").onclick = async () => {
  const enabled = selected();
  busy = true;
  refresh("Saving…");
  try {
    await request("tools", "PUT", { enabled });
    saved = new Set(enabled);
    busy = false;
    refresh("Saved. New runs will use these tools.");
  } catch (error) {
    busy = false;
    refresh(error.message, true);
  }
};
$("#done").onclick = async () => {
  if (dirty() && !confirm("Discard unsaved changes and close settings?")) return;
  busy = true;
  refresh();
  try {
    await request("close", "POST");
    sessionStorage.removeItem("vega-settings");
    rows.clear();
    $("#editor").hidden = $("footer").hidden = $("#done").hidden = $(".presets").hidden = true;
    $("h1").textContent = "Settings closed";
    $(".intro p").textContent = "You can close this tab. Saved settings apply on your next launch.";
  } catch (error) {
    busy = false;
    refresh(error.message, true);
  }
};
window.addEventListener("beforeunload", event => {
  if (dirty()) {
    event.preventDefault();
    event.returnValue = true;
  }
});
start().catch(error => { $("#loading").textContent = error.message; });
