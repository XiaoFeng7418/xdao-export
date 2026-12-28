"use strict";
const $ = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const system = matchMedia("(prefers-color-scheme: dark)");
let mode = "system";
const palette = () => mode === "system" ? (system.matches ? "dark" : "light") : mode;
document.documentElement.dataset.theme = palette();
const paths = {
  layers:"M3 7l9-5 9 5-9 5zM3 12l9 5 9-5M3 17l9 5 9-5",
  pulse:"M2 12h5l3-9 4 18 3-9h5", moon:"M21 14a9 9 0 0 1-11-11 9 9 0 1 0 11 11z",
  sun:"M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
  settings:"M9 4l1-2h4l1 2 2 1 2-.2 2.2 3.8-1.4 2v2.8l1.4 2-2.2 3.8-2-.2-2 1-1 2h-4l-1-2-2-1-2 .2-2.2-3.8 1.4-2v-2.8l-1.4-2L5 4.8 7 5zM15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0",
  person:"M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21a8 7 0 0 1 16 0",
  import:"M3 12v7a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7M12 16V3m-5 8 5 5 5-5",
  eye:"M2 12q10-15 20 0-10 15-20 0M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  code:"M7 6l-5 6 5 6M17 6l5 6-5 6M14 4l-4 16", file:"M5 2h9l5 5v15H5zM14 2v6h5M9 13h6m-6 4h4",
  book:"M12 6q-4-3-10-1v15q6-2 10 1 4-3 10-1V5q-6-2-10 1v15", text:"M4 8V4h16v4M12 5v15m-4 0h8",
  markdown:"M2 5h20v14H2zM6 15V9l3 4 3-4v6m5-6v6l-2-2m2 2 2-2",
  sliders:"M3 6h5m4 0h9M3 12h11m4 0h3M3 18h3m4 0h11M8 4v4h4V4zM14 10v4h4v-4zM6 16v4h4v-4z",
  down:"M6 9l6 6 6-6", folder:"M2 6q0-2 2-2h5l3 3h8q2 0 2 2v9q0 2-2 2H4q-2 0-2-2zM3 10h18",
  external:"M11 5H4v15h15v-7M14 3h7v7m0-7L10 14", download:"M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
  terminal:"M4 5l7 7-7 7m8 0h8", expand:"M4 10V4h6m4 0h6v6m0 4v6h-6m-4 0H4v-6",
  shrink:"M4 10h6V4m4 0v6h6m0 4h-6v6m-4 0v-6H4", shield:"M12 2 4 5v6q0 7 8 11 8-4 8-11V5zM9 12l2 2 4-5",
  trash:"M3 6h18m-13 0V3h8v3m-11 0 1 15h12l1-15m-9 4v7m4-7v7", close:"M5 5l14 14M5 19 19 5",
  network:"M2 9q10-9 20 0M5 13q7-7 14 0M8 17q4-4 8 0m-4 3h.01", plus:"M4 12h16M12 4v16"
};
function icon(key) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS(svg.namespaceURI, "path");
  for (const [attr, value] of Object.entries({viewBox:"0 0 24 24",class:"icon",fill:"none",stroke:"currentColor",
    "stroke-width":"1.7","stroke-linecap":"round","stroke-linejoin":"round","aria-hidden":"true"})) svg.setAttribute(attr,value);
  path.setAttribute("d",paths[key]);
  svg.append(path);
  return svg;
}
all("[data-icon]").forEach(item => item.prepend(icon(item.dataset.icon)));

// 在独立文档中排版。预览框使用隔离源，禁止执行脚本和加载外部资源。
const readerCSS = {{reader.css}};
let reading = null;
function showPreview(data) {
  reading = data;
  const frame = $("iframe");
  $(".paper").dataset.empty = String(!data);
  frame.hidden = !data;
  const badge = $("#readerInfo");
  badge.replaceChildren(icon("shield"), data ? "隔离预览 · 仅显示第一页文字，版式以导出文件为准" : "隔离预览 · 不加载图片或脚本");
  if (!data) { frame.removeAttribute("srcdoc"); return; }
  const doc = document.implementation.createHTMLDocument("");
  doc.documentElement.dataset.theme = palette();
  doc.documentElement.lang = "zh-CN";
  const policy = doc.createElement("meta");
  policy.httpEquiv = "Content-Security-Policy";
  policy.content = "default-src 'none'; style-src 'sha256-{{reader.hash}}'; base-uri 'none'; form-action 'none'";
  doc.head.prepend(policy);
  function append(parent, name, text = "") {
    const node = doc.createElement(name);
    node.textContent = text;
    parent.append(node);
    return node;
  }
  append(doc.head, "style", readerCSS);
  append(doc.body, "small", `${data.site === "bog" ? "B 岛" : "X 岛"}  /  No.${data.id}`);
  append(doc.body, "h1", data.title || "无标题");
  append(doc.body, "small", `共 ${data.replies} 条回复　·　第 1 页，共 ${data.pages} 页`);
  if (data.matched > data.posts.length) {
    append(doc.body, "p", `本页有 ${data.matched} 层符合条件，仅预览前 ${data.posts.length} 层。`);
  }
  if (!data.posts.length) append(doc.body, "p", "本页没有符合条件的楼层，请检查导出范围和作者筛选。");
  for (const post of data.posts) {
    const article = append(doc.body, "article");
    const head = append(article, "header");
    append(head, "strong", post.author || "无名氏");
    if (post.po) append(head, "b", "PO");
    append(head, "time", post.time);
    append(head, "span", post.id ? `#${post.floor} · No.${post.id}` : `#${post.floor}`);
    const lines = post.text.split("\n");
    let start = 0;
    while (start < lines.length && /^>>(?:No\.|Po\.)?[0-9]+$/i.test(lines[start].trim())) start++;
    if (start) append(article, "blockquote", lines.slice(0, start).join("\n"));
    if (start < lines.length) append(article, "p", lines.slice(start).join("\n"));
    if (post.images) append(article, "small", `附图 ${post.images} 张`);
  }
  frame.srcdoc = "<!doctype html>" + doc.documentElement.outerHTML;
}
function applyTheme() {
  const dark = palette() === "dark";
  document.documentElement.dataset.theme = palette();
  $("#theme").replaceChildren(icon(dark ? "sun" : "moon"), dark ? "浅色" : "深色");
  if (reading) showPreview(reading);
  return window.pywebview.api.set_theme(palette());
}
let noticeTimer;
function dismissNotice() {
  clearTimeout(noticeTimer);
  $("#toast").hidden = true;
}
function notify(message) {
  clearTimeout(noticeTimer);
  const toast = $("#toast");
  ($("dialog[open]") || document.body).append(toast);
  toast.textContent = message;
  toast.hidden = false;
  noticeTimer = setTimeout(() => { toast.hidden = true; }, 5000);
}
function focusReader(enabled) {
  document.body.classList.toggle("focus",enabled);
  const toggle = $("#expand");
  toggle.setAttribute("aria-pressed",String(enabled));
  toggle.title = enabled ? "退出专注阅读 (Esc)" : "专注阅读";
  toggle.setAttribute("aria-label",toggle.title);
  toggle.replaceChildren(icon(enabled ? "shrink" : "expand"));
}
function tab(logs) {
  $("#activity").hidden = !logs;
  $("#reader").hidden = logs;
  $("#readTab").setAttribute("aria-pressed",String(!logs));
  $("#logTab").setAttribute("aria-pressed",String(logs));
  if (innerWidth <= 710) $("aside").scrollIntoView();
}
function pageLimit(input) {
  // 先校验原文，避免科学记数或小数被转成整数，甚至下溢为默认值 0。
  const text = input.value.trim().replace(/[０-９]/g, digit => String(digit.charCodeAt(0) - 0xff10));
  if (!/^\d*$/.test(text)) return null;
  const pages = Number(text);
  return pages <= Number(input.dataset.limit) ? pages : null;
}
function focusRange(input) {
  $("#monitor").close();
  focusReader(false);
  $("#advanced").open = true;
  input.focus();
  input.select();
}
function showActiveOptions() {
  const fields = $("#export").elements;
  const filtered = /[^\s,]/.test(fields.include_hashes.value);
  $("#scope").hidden = filtered;
  $("#editAuthors").hidden = !filtered;
  $("#scopeLabel").htmlFor = filtered ? "editAuthors" : "scope";
  const labels = [], errors = [];
  const pages = pageLimit(fields.max_pages);
  fields.max_pages.setCustomValidity(pages === null
    ? "每串最多页数请填 1 到 " + fields.max_pages.dataset.limit + " 之间的整数。留空或填 0 使用默认上限。" : "");
  if (pages === null) errors.push("页数无效");
  else if (pages > 0) labels.push("最多 " + pages + " 页");
  for (const [name,label] of [["until_floor","截止楼层"],["until_post_id","截止回复号"]]) {
    const value = fields[name].value.trim().replace(name === "until_floor" ? /^[#＃]\s*/ : /^no[.．]\s*/i, "");
    if (!fields[name].validity.valid) errors.push(label + "无效");
    else if (/[^0０]/.test(value)) {
      if (!/^[0-9０-９]{1,19}$/.test(value)) labels.push("已设" + label);
      else labels.push(name === "until_floor" ? "到第 " + value + " 楼" : "到 No." + value);
    }
  }
  if (!fields.until_thread_id.validity.valid) errors.push("截止串号无效");
  else if (/[^0０]/.test(fields.until_thread_id.value.trim())) labels.push("已设截止串号（仅筛清单）");
  if (fields.skip_existing.checked) labels.push("跳过已有");
  if (!fields.use_cache.checked) labels.push("缓存已关");
  if (fields.merge_export.checked) labels.push("合并导出");
  $("#activeOptions").replaceChildren(...[...errors,...labels].map((label,index) => {
    const tag = document.createElement("span");
    if (index < errors.length) tag.dataset.level = "error";
    tag.textContent = label;
    return tag;
  }));
}
$("#editAuthors").onclick = () => {
  $("#advanced").open = true;
  $("[name=include_hashes]").focus();
};
$("#advanced").addEventListener("input", event => {
  if (cutoffFields.includes(event.target.name)) event.target.setCustomValidity("");
  showActiveOptions();
}, true);
let mergePreference = false;
function formatChanged() {
  const format = $("#export").elements.format_key.value;
  const images = $("[name=image_mode]");
  const folder = images.querySelector("[value=folder]");
  folder.hidden = folder.disabled = !["html","markdown"].includes(format);
  if (folder.disabled && images.value === "folder") images.value = "embed";
  images.disabled = format === "txt";
  const merge = $("[name=merge_export]");
  if (!merge.disabled) mergePreference = merge.checked;
  merge.disabled = format === "epub";
  merge.checked = !merge.disabled && mergePreference;
  $("#mergeLabel").textContent = merge.disabled ? "EPUB 逐串保存" : "合并导出";
  showActiveOptions();
}
$("#expand").onclick = () => focusReader(!document.body.classList.contains("focus"));
$("#readTab").onclick = () => tab(false);
$("#logTab").onclick = () => tab(true);
$("#home").onclick = () => { tab(false); $("#thread").focus(); };
$("#settings").onclick = () => $("#preferences").showModal();
$("#watch").onclick = () => {
  const enabled = $("#export").elements.use_cache.checked;
  const verify = $("#watches").elements.verify_cached;
  verify.disabled = !enabled;
  verify.closest("label").hidden = !enabled;
  $("#watchNoCache").hidden = enabled;
  $("#monitor").showModal();
};
all(".close").forEach(btn => btn.onclick = () => btn.closest("dialog").close());
all("[name=format_key]").forEach(input => input.onchange = formatChanged);
$("#advanced").ontoggle = event => {
  if (event.target.open) event.target.scrollIntoView({block:"nearest"});
};
all("form").forEach(form => {
  form.onsubmit = event => event.preventDefault();
  form.addEventListener("invalid", event => {
    const details = event.target.closest("details");
    if (details) details.open = true;
  },true);
});
window.addEventListener("keydown",event => {
  if ($("dialog[open]")) return;
  if (event.key === "Escape") focusReader(false);
  if (event.ctrlKey && event.key === "Enter") {
    event.preventDefault();
    if (!$("#start").disabled) $("#start").click();
  }
});
window.addEventListener("pywebviewready", async () => {
  const api = window.pywebview.api;
  try {
    if (window.pywebview.platform !== "edgechromium") throw Error("renderer");
    const example = await api.identify("12345678");
    if (example?.site !== "xdao" || example.id !== "12345678") throw Error("bridge");
    await connect();
    if (!await applyTheme()) throw Error("theme");
    $("#theme").onclick = async () => {
      mode = palette() === "dark" ? "light" : "dark";
      $("[name=appearance]").value = mode;
      await applyTheme();
      await request("theme",{mode}).catch(report);
    };
    system.onchange = () => { if (mode === "system") applyTheme(); };
    $("#theme").disabled = false;
    requestAnimationFrame(() => requestAnimationFrame(() => api.rendered()));
  } catch {
    notify("工作区加载失败，请重启程序。");
  }
}, {once:true});
