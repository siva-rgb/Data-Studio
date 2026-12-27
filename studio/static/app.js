"use strict";
const $ = (id) => document.getElementById(id);
const dark = matchMedia("(prefers-color-scheme: dark)");
const LIGHT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const DARK = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"];
let current = null;   // the open dataset
let running = null;   // the AbortController of the question being answered
let configured = false;
let limits = {};       // what the server accepts: max_upload and part, in bytes

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function notice(text) { $("notice").textContent = text || ""; $("notice").hidden = !text; }

async function api(path, options = {}) {
  if (options.json) options = { ...options, body: JSON.stringify(options.json), headers: { "Content-Type": "application/json" } };
  let reply;
  try { reply = await fetch(path, options); } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error("The server is not answering. Is it still running?");
  }
  if (!reply.ok) {
    const body = await reply.json().catch(() => ({}));
    throw new Error(typeof body.detail === "string" ? body.detail : `Something went wrong (${reply.status}).`);
  }
  return options.raw ? reply : reply.json();
}

const guard = (action) => async (...args) => {
  notice("");
  try { return await action(...args); } catch (error) { notice(error.message); }
};

const count = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;

function show(value) {
  if (value === null || value === undefined) return "–";
  if (typeof value !== "number") return String(value);
  return Number.isInteger(value) ? (Math.abs(value) >= 10000 ? value.toLocaleString() : String(value))
    : value.toLocaleString(undefined, { maximumFractionDigits: Math.abs(value) < 1 ? 4 : 2 });
}

// --- tables ---------------------------------------------------------------------------------------

function table(columns, rows) {
  const numeric = columns.map((_, i) => rows.some((r) => typeof r[i] === "number") && rows.every((r) => r[i] === null || typeof r[i] === "number"));
  const body = el("tbody");
  let sorted = null, down = false;
  const fill = (list) => body.replaceChildren(...list.map((row) => el("tr", {}, ...row.map((v, i) =>
    el("td", { className: v === null ? "none" : numeric[i] ? "number" : "", textContent: show(v), title: v === null ? "missing" : String(v) })))));
  const heads = columns.map((name, i) => {
    const head = el("th", { className: numeric[i] ? "number" : "" });
    head.append(el("button", { type: "button", textContent: name, title: `Sort by ${name}`, onclick: () => {
      down = sorted === i ? !down : false; sorted = i;
      heads.forEach((h) => h.removeAttribute("aria-sort"));
      head.setAttribute("aria-sort", down ? "descending" : "ascending");
      fill([...rows].sort((a, b) => {
        if (a[i] === null || b[i] === null) return (a[i] === null) - (b[i] === null);
        const order = numeric[i] ? a[i] - b[i] : String(a[i]).localeCompare(String(b[i]), undefined, { numeric: true });
        return down ? -order : order;
      }));
    } }));
    return head;
  });
  fill(rows);
  return el("div", { className: "scroll", tabIndex: 0 }, el("table", {}, el("thead", {}, el("tr", {}, ...heads)), body));
}

function saveCsv(title, columns, rows) {
  const cell = (v) => {
    let text = v === null || v === undefined ? "" : String(v);
    if (typeof v === "string" && /^[=+\-@\t\r]/.test(text)) text = "'" + text; // never a formula in a spreadsheet
    return /[",\n\r]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
  };
  const link = el("a", { download: `${title.replace(/[^\w -]+/g, "").slice(0, 60) || "data"}.csv`,
    href: URL.createObjectURL(new Blob(["\ufeff", [columns, ...rows].map((r) => r.map(cell).join(",")).join("\n")], { type: "text/csv" })) });
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

// --- charts ---------------------------------------------------------------------------------------

/** A figure's data as one table, for reading and for download. */
function figureTable(figure) {
  const keys = ["labels", "values", "x", "y", "z", "lat", "lon", "text"];
  const rows = [], used = new Set();
  for (const trace of figure.data) {
    if (Array.isArray(trace.z) && Array.isArray(trace.z[0])) {
      ["x", "y", "z"].forEach((k) => used.add(k));
      trace.z.forEach((line, i) => line.forEach((z, j) => rows.push({ series: trace.name, x: trace.x?.[j] ?? j, y: trace.y?.[i] ?? i, z })));
      continue;
    }
    const lists = keys.filter((k) => Array.isArray(trace[k]));
    lists.forEach((k) => used.add(k));
    const length = Math.max(0, ...lists.map((k) => trace[k].length));
    for (let i = 0; i < length; i++) rows.push({ series: trace.name, ...Object.fromEntries(lists.map((k) => [k, trace[k][i]])) });
  }
  const columns = keys.filter((k) => used.has(k));
  const label = (k) => figure.layout?.[`${k}axis`]?.title?.text || k;
  const several = figure.data.length > 1;
  const plain = (v) => v === undefined || v === null ? null : typeof v === "object" ? JSON.stringify(v) : v;
  return { columns: [...(several ? ["series"] : []), ...columns.map(label)],
    rows: rows.map((r) => [...(several ? [plain(r.series)] : []), ...columns.map((k) => plain(r[k]))]) };
}

const SHAPES = { bar: ["Bars", { type: "bar" }], line: ["Line", { type: "scatter", mode: "lines+markers", fill: "none" }],
  area: ["Area", { type: "scatter", mode: "lines", fill: "tozeroy" }], points: ["Points", { type: "scatter", mode: "markers", fill: "none" }] };

function canReshape(figure) {
  return figure.data.length > 0 && figure.data.every((t) => ["bar", "scatter", "scattergl"].includes(t.type || "scatter")
    && Array.isArray(t.x) && Array.isArray(t.y) && t.orientation !== "h" && !t.error_y && !t.base);
}

function draw(plot) {
  const css = getComputedStyle(document.body), ink = css.color;
  const probe = (name) => { const s = el("i", { style: `color:var(${name})` }); document.body.append(s); const c = getComputedStyle(s).color; s.remove(); return c; };
  const line = probe("--line"), quiet = probe("--quiet"), surface = probe("--surface");
  let text = JSON.stringify(plot.figure);
  if (dark.matches) LIGHT.forEach((c, i) => { text = text.replaceAll(c, DARK[i]); });
  const { data, layout = {} } = JSON.parse(text);
  if (plot.shape) for (const trace of data) {
    const color = trace.marker?.color ?? trace.line?.color;
    Object.assign(trace, SHAPES[plot.shape][1], { marker: { color }, line: typeof color === "string" ? { color, width: 2 } : { width: 2 } });
  }
  for (const trace of data) {
    // Labels computed to 17 digits are shortened; the full value stays in the tooltip and the table.
    const labels = trace.texttemplate ? [] : [trace.text ?? []].flat();
    if (labels.length && labels.every((v) => typeof v === "number")) {
      const most = Math.max(...labels.map(Math.abs));
      trace.texttemplate = most >= 10000 ? "%{text:.3~s}" : most >= 1 ? "%{text:,.2~f}" : "%{text:.3~f}";
    } else if (trace.texttemplate === "%{y}" || trace.texttemplate === "%{x}") {
      const key = trace.texttemplate[2], most = Math.max(...(trace[key] || []).map((v) => Math.abs(Number(v)) || 0));
      trace.texttemplate = `%{${key}:${most >= 10000 ? ".3~s" : most >= 1 ? ",.2~f" : ".3~f"}}`;
    }
  }
  const axis = { gridcolor: line, linecolor: line, zerolinecolor: line, tickfont: { color: quiet }, automargin: true };
  for (const name of new Set(["xaxis", "yaxis", ...Object.keys(layout).filter((k) => /^[xy]axis\d*$/.test(k))])) {
    layout[name] = { ...axis, ...(name[0] === "x" && !data.some((t) => (t.type || "scatter").startsWith("scatter") && t.mode === "markers") ? { showgrid: false } : {}), ...layout[name], automargin: true };
    delete layout[name].color;
  }
  delete layout.width; delete layout.height;
  Object.assign(layout, { autosize: true, paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)", font: { color: ink, family: css.fontFamily, size: 13 },
    colorway: dark.matches ? DARK : LIGHT, margin: { l: 56, r: 16, t: 16, b: 48, ...(layout.annotations ? { t: 36 } : {}) },
    hoverlabel: { bgcolor: surface, bordercolor: line, font: { color: ink } },
    legend: { orientation: "h", y: 1.02, yanchor: "bottom", x: 0, title: layout.legend?.title }, showlegend: layout.showlegend ?? (data.length > 1 || data[0]?.type === "pie") });
  if (data.length > 1) layout.margin.t = 48;
  return Plotly.react(plot, data, layout, { responsive: true, displaylogo: false, modeBarButtonsToRemove: ["lasso2d", "select2d"] });
}

// Plotly measures its box, so a chart is drawn once it is on screen.
const seen = new IntersectionObserver((entries) => entries.forEach((entry) => {
  if (!entry.isIntersecting) return;
  seen.unobserve(entry.target);
  draw(entry.target).catch(() => { entry.target.textContent = "This chart could not be drawn. Its data is under Show data."; });
}));
dark.addEventListener("change", () => document.querySelectorAll(".plot.js-plotly-plot").forEach(draw));
new ResizeObserver(() => document.querySelectorAll(".plot.js-plotly-plot").forEach((p) => p.offsetParent && Plotly.Plots.resize(p))).observe(document.querySelector("main"));

/** A chart or table with its controls. `pinId` is set on the dashboard. */
function card(block, { pinId, pinnable = true } = {}) {
  const tools = [], node = el("article", { className: "card" });
  const isChart = block.kind === "chart";
  const data = isChart ? figureTable(block.figure) : block;
  let content;
  if (isChart) {
    const plot = el("div", { className: "plot" }), rows = data.rows.slice(0, 500);
    plot.figure = block.figure;
    plot.setAttribute("role", "img"); plot.setAttribute("aria-label", block.title);
    const lines = el("div", { hidden: true });
    content = [plot, lines];
    if (canReshape(block.figure)) {
      const pick = el("select", { className: "small", onchange: () => { plot.shape = pick.value; draw(plot); } },
        el("option", { value: "", textContent: "Original chart" }), ...Object.entries(SHAPES).map(([value, [textContent]]) => el("option", { value, textContent })));
      pick.setAttribute("aria-label", "Chart type");
      tools.push(pick);
    }
    const toggle = el("button", { type: "button", className: "small", textContent: "Show data", onclick: () => {
      if (!lines.firstChild) lines.append(table(data.columns, rows));
      lines.hidden = !lines.hidden; plot.hidden = !lines.hidden;
      toggle.textContent = lines.hidden ? "Show data" : "Show chart";
    } });
    tools.push(toggle);
    seen.observe(plot);
  } else {
    content = [table(block.columns, block.rows)];
    if (block.total_rows > block.rows.length) content.push(el("p", { className: "quiet", textContent: `First ${block.rows.length} of ${count(block.total_rows, "row")}` }));
  }
  tools.push(el("button", { type: "button", className: "small", textContent: "CSV", title: "Download this data as CSV", onclick: () => saveCsv(block.title, data.columns, data.rows) }));
  if (pinId) tools.push(el("button", { type: "button", className: "small", textContent: "Remove", onclick: guard(async () => {
    await api(`/api/datasets/${current.id}/pins/${pinId}`, { method: "DELETE" });
    current.pins = current.pins.filter((p) => p.id !== pinId); drawBoard();
  }) }));
  else if (pinnable) {
    const pin = el("button", { type: "button", className: "small", textContent: "Pin", title: "Keep on the dashboard", onclick: guard(async () => {
      const owner = current;
      pin.disabled = true;
      try { owner.pins.push(await api(`/api/datasets/${owner.id}/pins`, { method: "POST", json: { block } })); pin.textContent = "Pinned"; }
      catch (error) { pin.disabled = false; throw error; }
    }) });
    tools.push(pin);
  }
  node.append(el("header", {}, el("h3", { textContent: block.title }), ...tools), ...content);
  return node;
}

// --- conversation ---------------------------------------------------------------------------------

function markdown(node, text) {
  node.innerHTML = DOMPurify.sanitize(marked.parse(text), { FORBID_TAGS: ["img", "style", "form", "input", "button"], FORBID_ATTR: ["style", "id", "class"] });
  node.querySelectorAll("a").forEach((a) => { a.target = "_blank"; a.rel = "noopener noreferrer"; });
  node.querySelectorAll("table").forEach((t) => { const box = el("div", { className: "scroll" }); t.replaceWith(box); box.append(t); });
}

function turn(question) {
  const list = el("div"), summary = el("summary", { textContent: "Reading the question" });
  const steps = el("details", { className: "steps" }, summary, list);
  const blocks = el("div", { className: "turn" }), answer = el("div", { className: "answer" }), meta = el("p", { className: "quiet" });
  const node = el("section", { className: "turn" }, el("div", { className: "asked", textContent: question }), steps, answer, blocks, meta);
  const outputs = [];
  return { node, answer, summary,
    step(purpose, code) {
      const output = el("pre", { hidden: true });
      outputs.push(output);
      list.append(el("h4", { textContent: purpose }), el("pre", { textContent: code }), output);
      summary.textContent = `${purpose}…`;
    },
    stepDone(index, ok, text) { const o = outputs[index]; o.textContent = text || "(nothing printed)"; o.hidden = false; o.classList.toggle("failed", !ok); summary.textContent = ok ? "Reading the result…" : "Correcting an error…"; },
    block(block) { blocks.append(card(block)); },
    finish(message) {
      steps.hidden = !outputs.length;
      summary.textContent = `How this was worked out (${count(outputs.length, "step")})`;
      answer.classList.toggle("problem", !message.meta.ok);
      markdown(answer, message.answer);
      const m = message.meta;
      meta.textContent = [m.model, `${m.seconds} s`, `${m.tokens.toLocaleString()} tokens`, m.cost_usd ? `$${m.cost_usd.toFixed(4)}` : ""].filter(Boolean).join(" · ");
    } };
}

function drawChat() {
  const chat = $("chat");
  chat.replaceChildren();
  if (!current.messages.length) {
    chat.append(el("div", { className: "ideas" }, el("h3", { textContent: "Some places to start" }), ...current.profile.questions.map((q) =>
      el("button", { type: "button", textContent: q, onclick: () => ask(q) }))));
    return;
  }
  chat.append(el("div", { className: "row" }, el("button", { type: "button", className: "small", textContent: "Clear conversation", onclick: guard(async () => {
    if (running) return notice("Stop the running question first.");
    await api(`/api/datasets/${current.id}/messages`, { method: "DELETE" }); current.messages = []; drawChat();
  }) })));
  for (const message of current.messages) {
    const view = turn(message.question);
    message.steps.forEach((s, i) => { view.step(s.purpose, s.code); view.stepDone(i, s.ok, s.output); });
    message.blocks.forEach(view.block);
    view.finish(message);
    chat.append(view.node);
  }
  chat.scrollTop = chat.scrollHeight;
}

const ask = guard(async (question) => {
  question = question.trim();
  if (!question || running) return;
  if (!configured) { openSettings(); return; }
  const dataset = current, chat = $("chat"), view = turn(question);
  if (!dataset.messages.length) chat.replaceChildren();
  chat.append(view.node);
  chat.scrollTop = chat.scrollHeight;
  $("question").value = ""; grow();
  running = new AbortController();
  $("send").textContent = "Stop";
  const follow = (change) => { const near = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 120; change(); if (near) chat.scrollTop = chat.scrollHeight; };
  let part = null, text = "", ended = false;
  const handle = (event) => follow(() => {
    if (event.type === "text") {
      if (event.part !== part) { part = event.part; text = ""; }
      text += event.text; markdown(view.answer, text); view.summary.textContent = "Writing the answer…";
    } else if (event.type === "step") { view.answer.replaceChildren(); view.step(event.purpose, event.code); }
    else if (event.type === "step_done") view.stepDone(event.index, event.ok, event.output);
    else if (event.type === "block") view.block(event.block);
    else if (event.type === "error") { ended = true; throw new Error(event.message); }
    else if (event.type === "done") { ended = true; dataset.messages.push(event.message); view.finish(event.message); }
  });
  try {
    const reply = await api(`/api/datasets/${dataset.id}/ask`, { method: "POST", json: { question, ...(limits.hosted ? { model: ownModel() } : {}) }, signal: running.signal, raw: true });
    const reader = reply.body.pipeThrough(new TextDecoderStream()).getReader();
    for (let rest = ""; ;) {
      const { done, value } = await reader.read();
      if (done) break;
      const lines = (rest + value).split("\n");
      rest = lines.pop();
      lines.filter(Boolean).forEach((l) => handle(JSON.parse(l)));
    }
    if (!ended) throw new Error("The connection ended before the answer was finished.");
  } catch (error) {
    const stopped = error.name === "AbortError";
    view.summary.textContent = stopped ? "Stopped" : "Not finished";
    view.answer.textContent = stopped ? "You stopped this question. It is not saved." : error.message;
    view.answer.classList.add("problem");
    if (!stopped && !$("question").value) { $("question").value = question; grow(); }
  } finally {
    running = null;
    $("send").textContent = "Ask";
  }
});

// --- data and dashboard ---------------------------------------------------------------------------

function drawData() {
  const p = current.profile, names = p.columns.map((c) => c.name);
  const about = p.columns.map((c) => [c.name, c.kind, c.missing, c.unique,
    c.min !== undefined ? `${show(c.min)} to ${show(c.max)}` + (c.mean != null ? `, average ${show(c.mean)}` : "") : (c.top || []).map(([v, n]) => `${v} (${n.toLocaleString()})`).join(", ")]);
  $("tab-data").replaceChildren(
    el("div", { className: "stack" }, el("h3", { textContent: "Columns" }), table(["Column", "Type", "Missing", "Distinct", "Range or most common"], about)),
    el("div", { className: "stack" }, el("h3", { textContent: "At a glance" }), el("div", { className: "grid" }, ...p.charts.map((c) => card(c)))),
    el("div", { className: "stack" }, el("h3", { textContent: `First ${count(p.preview.length, "row")}` }), table(names, p.preview)));
}

function drawBoard() {
  $("tab-board").replaceChildren(current.pins.length
    ? el("div", { className: "grid" }, ...current.pins.map((p) => card(p.block, { pinId: p.id })))
    : el("p", { className: "quiet", textContent: "Nothing pinned yet. Use Pin on any chart or table to keep it here." }));
}

function tab(name) {
  document.querySelectorAll("#tabs button").forEach((b) => b.setAttribute("aria-selected", b.dataset.tab === name));
  for (const other of ["ask", "data", "board"]) $(`tab-${other}`).hidden = other !== name;
  if (name === "data") drawData();
  if (name === "board") drawBoard();
}

// --- datasets -------------------------------------------------------------------------------------

async function listDatasets() {
  const found = await api("/api/datasets");
  $("datasets").replaceChildren(...found.map((d) => {
    const open = el("button", { type: "button", className: "open", onclick: guard(() => openDataset(d.id)) },
      el("span", { textContent: d.name, title: d.name }), el("small", { textContent: `${count(d.rows, "row")}, ${count(d.columns, "column")}` }));
    const remove = el("button", { type: "button", className: "delete", textContent: "×", title: `Delete ${d.name}`, onclick: guard(async () => {
      // A second click confirms, so nothing is lost to a slip.
      if (!remove.sure) { remove.sure = true; remove.textContent = "Delete?"; setTimeout(() => { remove.sure = false; remove.textContent = "×"; }, 4000); return; }
      await api(`/api/datasets/${d.id}`, { method: "DELETE" });
      if (current?.id === d.id) { current = null; $("work").hidden = true; $("welcome").hidden = false; }
      await listDatasets();
    }) });
    remove.setAttribute("aria-label", `Delete ${d.name}`);
    return el("div", { className: `dataset${current?.id === d.id ? " on" : ""}` }, open, remove);
  }));
  return found;
}

async function openDataset(id) {
  if (running) { notice("Wait for the answer, or stop it, before opening another file."); return; }
  current = await api(`/api/datasets/${id}`);
  const p = current.profile;
  $("name").textContent = current.name;
  $("facts").textContent = [count(p.rows, "row"), count(p.columns.length, "column"), count(p.duplicates, "duplicate row"), count(p.missing, "missing value")].join(" · ");
  $("welcome").hidden = true; $("work").hidden = false;
  drawChat(); tab("ask");
  await listDatasets();
}

const upload = guard(async (file) => {
  if (!file) return;
  if (running) throw new Error("Wait for the answer, or stop it, before uploading.");
  if (file.size > limits.max_upload) throw new Error(`The file is over ${limits.max_upload / 2 ** 20} MB.`);
  const button = $("upload"), id = crypto.randomUUID().replaceAll("-", "");
  button.disabled = $("drop").disabled = true;
  try {
    for (let n = 0; n * limits.part < file.size; n++) {
      button.textContent = `Uploading ${Math.floor(100 * n * limits.part / file.size)}%…`;
      await api(`/api/uploads/${id}/${n}`, { method: "PUT", body: file.slice(n * limits.part, (n + 1) * limits.part) });
    }
    button.textContent = "Reading the file…";
    await openDataset((await api("/api/datasets", { method: "POST", json: { id, name: file.name } })).id);
  }
  finally { button.disabled = $("drop").disabled = false; button.textContent = "Upload a file"; $("file").value = ""; }
});

// --- settings -------------------------------------------------------------------------------------

// On a hosted studio each visitor uses their own key. It is kept in this tab only and sent with each question.
const ownModel = () => JSON.parse(sessionStorage.getItem("model") || "null");

function showSettings(s) {
  limits = s;
  const own = s.hosted ? ownModel() : null;
  if (own) s = { ...s, configured: true, base_url: own.base_url, model: own.model, host: new URL(own.base_url).host, source: "this browser tab" };
  configured = s.configured;
  $("max-upload").textContent = s.max_upload / 2 ** 20;
  for (const node of document.querySelectorAll("[data-hosted]")) node.hidden = (node.dataset.hosted === "yes") !== s.hosted;
  $("model-name").textContent = s.configured ? s.model : "Add an API key";
  $("model-source").textContent = s.configured ? s.host : "Needed to ask questions";
  $("settings-now").textContent = s.configured ? `In use: ${s.model} at ${s.host}. Key from: ${s.source}.` : "No API key is set yet.";
  $("base-url").value = s.base_url || ""; $("model").value = s.model || ""; $("api-key").value = "";
  $("api-key").placeholder = s.configured ? "Leave empty to keep the current key" : "Paste your key";
}
function openSettings() { $("settings-result").textContent = ""; $("settings").showModal(); }

$("settings-form").onsubmit = async (event) => {
  event.preventDefault();
  const result = $("settings-result");
  result.textContent = "Testing…";
  try {
    const entered = { base_url: $("base-url").value.trim(), api_key: $("api-key").value.trim(), model: $("model").value.trim() };
    let test;
    if (limits.hosted) {
      const kept = ownModel();
      if (!entered.api_key && kept?.base_url === entered.base_url) entered.api_key = kept.api_key; // never sent to a new address
      test = await api("/api/settings/test", { method: "POST", json: entered });
      sessionStorage.setItem("model", JSON.stringify(entered));
      showSettings(limits);
    } else {
      showSettings(await api("/api/settings", { method: "POST", json: entered }));
      test = await api("/api/settings/test", { method: "POST" });
    }
    $("models").replaceChildren(...test.models.map((value) => el("option", { value })));
    result.textContent = test.message;
  } catch (error) { result.textContent = error.message; }
};
$("settings-reset").onclick = guard(async () => { showSettings(await api("/api/settings", { method: "DELETE" })); $("settings-result").textContent = "Done."; });
$("forget-key").onclick = () => { sessionStorage.removeItem("model"); showSettings(limits); $("settings-result").textContent = "Your key is removed from this browser."; };
$("settings-close").onclick = () => $("settings").close();
$("open-settings").onclick = openSettings;

// --- wiring ---------------------------------------------------------------------------------------

function grow() { const q = $("question"); q.style.height = "auto"; q.style.height = `${q.scrollHeight + 2}px`; }
$("question").oninput = grow;
$("question").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!running) ask($("question").value); } };
$("form").onsubmit = (e) => { e.preventDefault(); if (running) running.abort(); else ask($("question").value); };
$("upload").onclick = $("drop").onclick = () => $("file").click();
$("file").onchange = () => upload($("file").files[0]);
document.querySelectorAll("#tabs button").forEach((b) => { b.onclick = () => tab(b.dataset.tab); });
document.ondragover = (e) => { e.preventDefault(); document.body.classList.add("dragging"); };
document.ondragleave = (e) => { if (!e.relatedTarget) document.body.classList.remove("dragging"); };
document.ondrop = (e) => { e.preventDefault(); document.body.classList.remove("dragging"); upload(e.dataTransfer.files[0]); };

const start = guard(async () => {
  showSettings(await api("/api/settings"));
  const found = await listDatasets();
  if (found.length && !current) await openDataset(found[0].id);
});

start();
