"use strict";
const $ = id => document.getElementById(id);
const ICONS = {
  dir: "M3 6a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z",
  image: "M4 5h16v14H4zM4 16l5-5 4 4 3-3 4 4M15 9h.01",
  video: "M4 5h16v14H4zM10 9l5 3-5 3z",
  audio: "M9 18V6l10-2v12M9 18a2.500 2.500 0 1 1-5 0 2.500 2.500 0 0 1 5 0zM19 16a2.500 2.500 0 1 1-5 0 2.500 2.500 0 0 1 5 0z",
  file: "M6 3h8l4 4v14H6zM14 3v4h4",
};
const JUNK = new Set([".DS_Store", "Thumbs.db", "desktop.ini"]);
let cwd = "", items = [], sort = { key: "name", dir: 1 }, request = 0, toastTimer, searchTimer;
const selected = new Set();

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function icon(kind) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg"), path = document.createElementNS(ns, "path");
  for (const [k, v] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 1.7, "stroke-linejoin": "round", "aria-hidden": "true" })) svg.setAttribute(k, v);
  path.setAttribute("d", ICONS[kind]);
  svg.append(path);
  return svg;
}

function size(n) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < 4) { n /= 1024; i++; }
  return `${i && n < 100 ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
}

function toast(text) {
  $("toast").textContent = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").textContent = ""; }, 3500);
}

function showLogin() {
  $("app").hidden = true;
  $("login").hidden = false;
  $("password").focus();
}

async function api(path, body) {
  let res;
  try {
    res = await fetch(path, body && { method: "POST", headers: { "X-Pi-Cloud": "1" }, body: JSON.stringify(body) });
  } catch {
    throw new Error("서버에 연결할 수 없어");
  }
  const data = await res.json().catch(() => ({ error: "서버 응답이 이상해" }));
  if (res.status === 401 && path !== "/api/login") showLogin();
  if (!res.ok) throw new Error(data.error);
  return data;
}

const fileUrl = (item, download) => `/api/file?path=${encodeURIComponent(item.path)}${download ? "&download=1" : ""}`;

// 확인창과 이름 입력창을 겸한다. 취소하면 null.
function ask(text, { value, ok = "확인", danger = false } = {}) {
  const dialog = $("ask"), input = $("ask-input"), hasInput = value !== undefined;
  $("ask-text").textContent = text;
  input.hidden = !hasInput;
  input.required = hasInput;
  input.value = value || "";
  $("ask-ok").textContent = ok;
  $("ask-ok").classList.toggle("danger", danger);
  dialog.returnValue = "";
  dialog.showModal();
  if (hasInput) {
    input.focus();
    const dot = input.value.lastIndexOf(".");
    input.setSelectionRange(0, dot > 0 ? dot : input.value.length);
  } else $("ask-cancel").focus();
  return new Promise(done => dialog.addEventListener("close", () =>
    done(dialog.returnValue === "ok" ? (hasInput ? input.value : true) : null), { once: true }));
}

function view(item) {
  const kind = item.type.split("/")[0], url = fileUrl(item);
  let node;
  if (kind === "image" && item.type !== "image/svg+xml") node = el("img", { src: url, alt: item.name });
  else if (kind === "video" || kind === "audio") node = el(kind, { src: url, controls: true, autoplay: true });
  else if (item.type === "application/pdf") node = el("iframe", { src: url, title: item.name });
  if (!node) return download([item]);
  node.onerror = () => $("viewer-body").replaceChildren(el("p", { textContent: "이 브라우저에서는 미리 볼 수 없어. 다운로드해서 열어줘." }));
  $("viewer-name").textContent = item.name;
  $("viewer-download").href = fileUrl(item, true);
  $("viewer-body").replaceChildren(node);
  $("viewer").showModal();
}

// 파일 하나는 그대로, 폴더나 여러 개는 zip으로 받는다
function download(list) {
  if (!list.length) return;
  const single = list.length === 1 && !list[0].dir;
  const href = single ? fileUrl(list[0], true) : "/api/zip?" + list.map(i => "path=" + encodeURIComponent(i.path)).join("&");
  el("a", { href, download: "" }).click();
}

const picked = () => items.filter(i => selected.has(i.path));

async function renameSelected() {
  const [item, ...rest] = picked();
  if (!item || rest.length) return;
  const name = await ask("새 이름", { value: item.name });
  if (!name || name === item.name) return;
  try { await api("/api/rename", { path: item.path, name }); } catch (e) { toast(e.message); }
  await load();
}

async function deleteSelected() {
  const list = picked();
  if (!list.length) return;
  const what = list.length === 1 ? `"${list[0].name}"` : `고른 ${list.length}개`;
  const inside = list.some(i => i.dir) ? "\n폴더 안에 든 것도 모두 지워져." : "";
  if (!await ask(`${what} 항목을 삭제할까?${inside}\n되돌릴 수 없어.`, { ok: "삭제", danger: true })) return;
  try { for (const i of list) await api("/api/delete", { path: i.path }); } catch (e) { toast(e.message); }
  await load();
}

function syncSelection() {
  const n = selected.size;
  $("count").textContent = n ? `${n}개 선택` : `${items.length}개 항목`;
  $("sel-download").disabled = $("sel-delete").disabled = !n;
  $("sel-rename").disabled = n !== 1;
  $("all").checked = n > 0 && n === items.length;
  $("all").indeterminate = n > 0 && n < items.length;
  for (const tr of $("list").children) {
    const on = selected.has(tr.item.path);
    tr.classList.toggle("on", on);
    tr.querySelector("input").checked = on;
  }
}

function row(item, searching) {
  const kind = item.type.split("/")[0];
  const label = el("span", { title: item.name }, item.name);
  if (searching) label.append(el("small", { textContent: "/" + item.path.split("/").slice(0, -1).join("/") }));
  const box = el("input", { type: "checkbox", ariaLabel: `${item.name} 선택`, onchange: () => {
    box.checked ? selected.add(item.path) : selected.delete(item.path);
    syncSelection();
  } });
  const open = el("button", { className: item.dir ? "open dir" : "open", onclick: () => item.dir ? go(item.path) : view(item) },
    icon(item.dir ? "dir" : ICONS[kind] ? kind : "file"), label);
  const date = new Date(item.mtime * 1000).toLocaleString("ko-KR", { dateStyle: "medium", timeStyle: "short" });
  const tr = el("tr", { item },
    el("td", { className: "check" }, box), el("td", {}, open),
    el("td", { className: "num", textContent: item.dir ? "" : size(item.size) }), el("td", { className: "date", textContent: date }));
  // 줄의 빈 곳을 눌러도 선택된다
  tr.onclick = e => { if (!e.target.closest("button, input")) box.click(); };
  return tr;
}

function render() {
  const q = $("search").value.trim(), { key, dir } = sort;
  items.sort((a, b) => b.dir - a.dir || dir * (key === "name" ? 0 : a[key] - b[key]) ||
    (key === "name" ? dir : 1) * a.name.localeCompare(b.name, "ko", { numeric: true }));
  document.querySelectorAll("[data-sort]").forEach(b => {
    const on = b.dataset.sort === key;
    b.textContent = b.textContent.replace(/ [↑↓]$/, "") + (on ? (dir > 0 ? " ↑" : " ↓") : "");
    b.parentElement.ariaSort = on ? (dir > 0 ? "ascending" : "descending") : "none";
  });
  $("list").replaceChildren(...items.map(i => row(i, !!q)));
  $("empty").hidden = items.length > 0;
  $("empty").textContent = q ? "찾는 파일이 없어" : "아직 비어 있어. 파일이나 폴더를 여기로 끌어다 놓아봐.";
  syncSelection();
}

function crumbs() {
  const parts = cwd ? cwd.split("/") : [];
  $("crumbs").replaceChildren(el("button", { textContent: "전체 파일", onclick: () => go("") }));
  parts.forEach((name, i) => $("crumbs").append("/", el("button", { textContent: name, onclick: () => go(parts.slice(0, i + 1).join("/")) })));
}

async function load() {
  const id = ++request, q = $("search").value.trim();
  try {
    const data = await api(q ? `/api/search?q=${encodeURIComponent(q)}` : `/api/list?path=${encodeURIComponent(cwd)}`);
    if (id !== request) return;  // 더 최근 요청이 있으면 버린다
    $("login").hidden = true;
    $("app").hidden = false;
    items = data.items;
    const paths = new Set(items.map(i => i.path));
    for (const p of selected) if (!paths.has(p)) selected.delete(p);
    crumbs();
    render();
    const { used, limit } = data.usage;
    $("meter").value = Math.min(1, used / limit);
    $("usage").textContent = `${size(used)} / ${size(limit)}`;
    $("full").hidden = used < limit;
  } catch (e) {
    if (id !== request || !$("login").hidden) return;
    $("app").hidden = false;
    items = [];
    selected.clear();
    render();
    $("empty").textContent = e.message;
  }
}

function go(path) {
  $("search").value = "";
  if (path === cwd) return load();
  location.hash = encodeURIComponent(path);
}

function readHash() {
  try { cwd = decodeURIComponent(location.hash.slice(1)); } catch { cwd = ""; }
  selected.clear();
  return load();
}

// 업로드: { file, sub(하위 폴더), folder(올릴 위치) }를 하나씩 차례로 보낸다
const up = { queue: [], busy: false, total: 0, done: 0, failed: 0, bytes: 0, sent: 0, cancelled: false, xhr: null };

async function send(job, onProgress) {
  await api(`/api/check?size=${job.file.size}`);
  if (up.cancelled) return;
  const query = new URLSearchParams({ path: job.folder, sub: job.sub, name: job.file.name });
  await new Promise((done, fail) => {
    const xhr = up.xhr = new XMLHttpRequest();
    xhr.open("PUT", `/api/upload?${query}`);
    xhr.setRequestHeader("X-Pi-Cloud", "1");
    xhr.upload.onprogress = e => onProgress(e.loaded);
    xhr.onabort = () => fail(new Error("취소됨"));
    xhr.onerror = () => fail(new Error("연결이 끊겼어"));
    xhr.onload = () => {
      if (xhr.status === 201) return done();
      let text = "업로드 실패";
      try { text = JSON.parse(xhr.responseText).error; } catch { /* 기본 문구 사용 */ }
      fail(new Error(text));
    };
    xhr.send(job.file);
  });
}

function showUploads(loaded = 0) {
  $("uploads").hidden = false;
  $("uploads-close").hidden = up.busy;
  $("uploads-cancel").hidden = !up.busy;
  $("uploads-bar").value = up.bytes ? (up.sent + loaded) / up.bytes : 1;
  $("uploads-title").textContent = up.busy ? `업로드 중 ${up.done + up.failed + 1} / ${up.total}`
    : up.cancelled ? `업로드 취소됨 (${up.done}개는 이미 올라감)`
    : up.failed ? `${up.done}개 완료, ${up.failed}개 실패` : `${up.done}개 업로드 완료`;
}

async function upload(jobs) {
  jobs = jobs.filter(j => !JUNK.has(j.file.name)).map(j => ({ ...j, folder: cwd }));
  if (!jobs.length) return;
  if (!up.busy) {
    Object.assign(up, { total: 0, done: 0, failed: 0, bytes: 0, sent: 0, cancelled: false });
    $("uploads-errors").replaceChildren();
  }
  up.queue.push(...jobs);
  up.total += jobs.length;
  up.bytes += jobs.reduce((n, j) => n + j.file.size, 0);
  if (up.busy) return;
  up.busy = true;
  while (up.queue.length && !up.cancelled) {
    const job = up.queue.shift();
    up.xhr = null;
    $("uploads-now").textContent = job.file.name;
    showUploads();
    try {
      await send(job, showUploads);
      if (up.cancelled && up.xhr?.status !== 201) break;
      up.done++;
    } catch (e) {
      if (up.cancelled) break;
      up.failed++;
      $("uploads-errors").append(el("li", { textContent: `${job.file.name}: ${e.message}` }));
    }
    up.sent += job.file.size;
  }
  up.busy = false;
  up.queue = [];
  up.xhr = null;
  $("uploads-now").textContent = "";
  showUploads();
  await load();
}

async function readEntry(entry, sub = "") {
  if (entry.isFile) return [{ file: await new Promise((ok, no) => entry.file(ok, no)), sub }];
  const reader = entry.createReader(), found = [];
  for (;;) {  // 브라우저가 한 번에 100개까지만 주므로 빌 때까지 읽는다
    const batch = await new Promise((ok, no) => reader.readEntries(ok, no));
    if (!batch.length) return found;
    for (const e of batch) found.push(...await readEntry(e, sub ? `${sub}/${entry.name}` : entry.name));
  }
}

$("login").onsubmit = async e => {
  e.preventDefault();
  $("login-error").textContent = "";
  try {
    await api("/api/login", { password: $("password").value });
    $("password").value = "";
    $("login").hidden = true;
    await load();
  } catch (err) { $("login-error").textContent = err.message; }
};
$("logout").onclick = async () => {
  try { await api("/api/logout", {}); showLogin(); } catch (e) { toast(e.message); }
};
$("pick").onclick = () => $("files").click();
$("files").onchange = () => { upload([...$("files").files].map(file => ({ file, sub: "" }))); $("files").value = ""; };
$("pick-folder").onclick = () => $("folder-files").click();
$("folder-files").onchange = () => {
  upload([...$("folder-files").files].map(file => ({ file, sub: file.webkitRelativePath.split("/").slice(0, -1).join("/") })));
  $("folder-files").value = "";
};
$("new-folder").onclick = async () => {
  const name = await ask("새 폴더 이름", { value: "", ok: "만들기" });
  if (!name) return;
  try { await api("/api/mkdir", { path: cwd, name }); } catch (e) { toast(e.message); }
  await load();
};
$("search").oninput = () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => { selected.clear(); load(); }, 300); };
$("all").onchange = () => {
  selected.clear();
  if ($("all").checked) items.forEach(i => selected.add(i.path));
  syncSelection();
};
document.querySelectorAll("[data-sort]").forEach(b => { b.onclick = () => {
  sort = { key: b.dataset.sort, dir: sort.key === b.dataset.sort ? -sort.dir : 1 };
  render();
}; });
$("sel-download").onclick = () => download(picked());
$("sel-rename").onclick = renameSelected;
$("sel-delete").onclick = deleteSelected;
$("uploads-cancel").onclick = () => {
  up.cancelled = true;
  up.xhr?.abort();  // 올리던 파일의 조각은 서버가 지운다
};
$("uploads-close").onclick = () => { $("uploads").hidden = true; };
$("ask-cancel").onclick = () => $("ask").close("");
$("viewer-close").onclick = () => $("viewer").close();
$("viewer").onclose = () => $("viewer-body").replaceChildren();

addEventListener("keydown", e => {
  const typing = e.target.matches("input:not([type=checkbox])");
  if (typing || $("app").hidden || document.querySelector("dialog[open]")) return;
  if (e.key === "Delete") deleteSelected();
  else if (e.key === "F2") renameSelected();
  else if (e.key === "Escape") { selected.clear(); syncSelection(); }
  else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a") { items.forEach(i => selected.add(i.path)); syncSelection(); }
  else return;
  e.preventDefault();
});
addEventListener("beforeunload", e => { if (up.busy) e.preventDefault(); });

const hasFiles = e => e.dataTransfer && e.dataTransfer.types.includes("Files") && !$("app").hidden;
addEventListener("dragover", e => { if (hasFiles(e)) { e.preventDefault(); $("drop").hidden = false; } });
addEventListener("dragleave", e => { if (!e.relatedTarget) $("drop").hidden = true; });
addEventListener("drop", async e => {
  $("drop").hidden = true;
  if (!hasFiles(e)) return;
  e.preventDefault();
  // 이벤트가 끝나면 목록이 사라지므로 먼저 모두 꺼내둔다
  const dropped = [...e.dataTransfer.items].filter(i => i.kind === "file")
    .map(i => ({ entry: i.webkitGetAsEntry?.(), file: i.getAsFile() }));
  try {
    const jobs = [];
    for (const { entry, file } of dropped) {
      if (entry?.isDirectory) jobs.push(...await readEntry(entry));
      else if (file) jobs.push({ file, sub: "" });
    }
    await upload(jobs);
  } catch { toast("끌어온 파일을 읽지 못했어"); }
});
addEventListener("hashchange", readHash);
readHash();
