"use strict";
const $ = id => document.getElementById(id);
const ICONS = {
  dir: "M3 6a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z",
  image: "M4 5h16v14H4zM4 16l5-5 4 4 3-3 4 4M15 9h.01",
  video: "M4 5h16v14H4zM10 9l5 3-5 3z",
  audio: "M9 18V6l10-2v12M9 18a2.500 2.500 0 1 1-5 0 2.500 2.500 0 0 1 5 0zM19 16a2.500 2.500 0 1 1-5 0 2.500 2.500 0 0 1 5 0z",
  file: "M6 3h8l4 4v14H6zM14 3v4h4",
};
let cwd = "", request = 0, toastTimer, searchTimer;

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

async function act(path, body) {
  try { await api(path, body); } catch (e) { toast(e.message); }
  await load();
}

function view(item) {
  const kind = item.type.split("/")[0], url = fileUrl(item);
  let node;
  if (item.type === "image/svg+xml") node = null;
  else if (kind === "image") node = el("img", { src: url, alt: item.name });
  else if (kind === "video" || kind === "audio") node = el(kind, { src: url, controls: true, autoplay: true, playsInline: true });
  else if (item.type === "application/pdf") node = el("iframe", { src: url, title: item.name });
  if (!node) return download(item);
  node.onerror = () => $("viewer-body").replaceChildren(el("p", { textContent: "이 브라우저에서는 미리 볼 수 없어. 다운로드해서 열어줘." }));
  $("viewer-name").textContent = item.name;
  $("viewer-download").href = fileUrl(item, true);
  $("viewer-body").replaceChildren(node);
  $("viewer").showModal();
}

const download = item => el("a", { href: fileUrl(item, true), download: item.name }).click();

function row(item, searching) {
  const kind = item.type.split("/")[0];
  const info = [item.dir ? "폴더" : size(item.size), new Date(item.mtime * 1000).toLocaleDateString("ko-KR")];
  if (searching) info.push("/" + item.path.split("/").slice(0, -1).join("/"));
  const open = el("button", { className: item.dir ? "open dir" : "open", onclick: () => item.dir ? go(item.path) : view(item) },
    icon(item.dir ? "dir" : ICONS[kind] ? kind : "file"),
    el("span", {}, item.name, el("small", { textContent: info.join(" · ") })));
  const more = el("button", { className: "more", textContent: "⋯", ariaLabel: `${item.name} 메뉴`, ariaExpanded: "false" });
  const li = el("li", {}, open, more);
  more.onclick = () => {
    const wasOpen = more.ariaExpanded === "true";
    document.querySelectorAll("#list .menu").forEach(m => m.remove());
    document.querySelectorAll("#list .more").forEach(m => { m.ariaExpanded = "false"; });
    if (wasOpen) return;
    more.ariaExpanded = "true";
    const menu = el("li", { className: "menu" });
    if (!item.dir) menu.append(el("button", { textContent: "다운로드", onclick: () => download(item) }));
    menu.append(
      el("button", { textContent: "이름 바꾸기", onclick: async () => {
        const name = await ask("새 이름", { value: item.name });
        if (name) act("/api/rename", { path: item.path, name });
      } }),
      el("button", { textContent: "삭제", onclick: async () => {
        const text = `"${item.name}"${item.dir ? " 폴더와 안에 든 것을 모두" : " 파일을"} 삭제할까? 되돌릴 수 없어.`;
        if (await ask(text, { ok: "삭제", danger: true })) act("/api/delete", { path: item.path });
      } }));
    li.after(menu);
  };
  return li;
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
    crumbs();
    $("list").replaceChildren(...data.items.map(i => row(i, !!q)));
    $("empty").hidden = data.items.length > 0;
    $("empty").textContent = q ? "찾는 파일이 없어" : "아직 비어 있어. 업로드를 눌러 파일을 올려봐.";
    const { total, free } = data.usage;
    $("meter").value = (total - free) / total;
    $("usage").textContent = `${size(total)} 중 ${size(free)} 남음`;
  } catch (e) {
    if (id !== request || !$("login").hidden) return;
    $("app").hidden = false;
    $("list").replaceChildren();
    $("empty").hidden = false;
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
  return load();
}

function uploadOne(file, folder) {
  const bar = el("progress", { max: 1, value: 0 }), li = el("li", {}, file.name, bar);
  $("uploads").append(li);
  return new Promise(done => {
    const xhr = new XMLHttpRequest();
    const failed = text => {
      li.className = "bad";
      li.replaceChildren(`${file.name}: ${text} `, el("button", { textContent: "닫기", onclick: () => li.remove() }));
      done();
    };
    xhr.open("PUT", `/api/upload?path=${encodeURIComponent(folder)}&name=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader("X-Pi-Cloud", "1");
    xhr.upload.onprogress = e => { bar.value = e.loaded / (e.total || 1); };
    xhr.onerror = () => failed("업로드 실패");
    xhr.onload = () => {
      if (xhr.status === 201) { li.remove(); return done(); }
      let text = "업로드 실패";
      try { text = JSON.parse(xhr.responseText).error; } catch { /* 기본 문구 사용 */ }
      failed(text);
    };
    xhr.send(file);
  });
}

// 파이에 무리가 가지 않도록 한 번에 하나씩 올린다
let queue = Promise.resolve();
function upload(files) {
  const folder = cwd, list = [...files];
  queue = queue.then(async () => {
    for (const f of list) await uploadOne(f, folder);
    await load();
  });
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
$("files").onchange = () => { upload($("files").files); $("files").value = ""; };
$("new-folder").onclick = async () => {
  const name = await ask("새 폴더 이름", { value: "", ok: "만들기" });
  if (name) act("/api/mkdir", { path: cwd, name });
};
$("search").oninput = () => { clearTimeout(searchTimer); searchTimer = setTimeout(load, 300); };
$("ask-cancel").onclick = () => $("ask").close("");
$("viewer-close").onclick = () => $("viewer").close();
$("viewer").onclose = () => $("viewer-body").replaceChildren();

const hasFiles = e => e.dataTransfer && e.dataTransfer.types.includes("Files") && !$("app").hidden;
addEventListener("dragover", e => { if (hasFiles(e)) { e.preventDefault(); $("drop").hidden = false; } });
addEventListener("dragleave", e => { if (!e.relatedTarget) $("drop").hidden = true; });
addEventListener("drop", e => {
  $("drop").hidden = true;
  if (!hasFiles(e)) return;
  e.preventDefault();
  const items = [...e.dataTransfer.items].filter(i => i.kind === "file");
  if (items.some(i => i.webkitGetAsEntry?.()?.isDirectory)) toast("폴더째로는 못 올려. 안의 파일을 선택해줘.");
  upload(items.filter(i => !i.webkitGetAsEntry?.()?.isDirectory).map(i => i.getAsFile()).filter(Boolean));
});
addEventListener("hashchange", readHash);
readHash();
