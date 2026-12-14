"use strict";
const $ = selector => document.querySelector(selector);
const system = matchMedia("(prefers-color-scheme: dark)");
let mode = "system";
const palette = () => mode === "system" ? (system.matches ? "dark" : "light") : mode;
document.documentElement.dataset.theme = palette();

// Create only text nodes for post data in a detached document. The serialized copy is
// rendered in a unique-origin frame with no scripts, forms, navigation or network assets.
function showPreview(title, paragraphs) {
  const doc = document.implementation.createHTMLDocument("");
  const policy = doc.createElement("meta");
  policy.httpEquiv = "Content-Security-Policy";
  policy.content = "default-src 'none'; base-uri 'none'; form-action 'none'";
  const colors = doc.createElement("meta");
  colors.name = "color-scheme";
  colors.content = palette();
  doc.head.prepend(policy, colors);
  const heading = doc.createElement("h2");
  heading.textContent = title;
  doc.body.append(heading);
  for (const paragraph of paragraphs) {
    const p = doc.createElement("p");
    p.textContent = paragraph;
    doc.body.append(p);
  }
  const frame = $("iframe");
  return new Promise(resolve => {
    frame.addEventListener("load", resolve, {once:true});
    frame.srcdoc = "<!doctype html>" + doc.documentElement.outerHTML;
  });
}

async function applyTheme() {
  document.documentElement.dataset.theme = palette();
  $("#theme").textContent = {system:"跟随系统",light:"浅色",dark:"深色"}[mode];
  if (!await window.pywebview.api.set_theme(palette())) throw Error("theme");
  await showPreview("岛上的第一封信", [
    "下过雨的傍晚，渡船慢慢靠岸。远处灯塔亮起来的时候，正好翻到那年写下的第一条回复。",
    "有人留了一句：等风停了，再来。",
    "这里是本地排版示例。手动切换配色，预览与标题栏也会一起变化。"
  ]);
}

window.addEventListener("pywebviewready", async () => {
  const api = window.pywebview.api;
  try {
    if (window.pywebview.platform !== "edgechromium") throw Error("renderer");
    const example = await api.identify("12345678");
    if (example?.site !== "xdao" || example.id !== "12345678") throw Error("bridge");
    await applyTheme();
    $("form").addEventListener("submit", async event => {
      event.preventDefault();
      const result = await api.identify($("#thread").value);
      $("output").textContent = result
        ? `${result.site === "bog" ? "B 岛" : "X 岛"} · No.${result.id}`
        : "无法识别，请检查地址或串号。";
    });
    $("#theme").onclick = () => {
      mode = {system:"light",light:"dark",dark:"system"}[mode];
      applyTheme();
    };
    system.onchange = () => { if (mode === "system") applyTheme(); };
    $("#check").disabled = $("#theme").disabled = false;
    $("output").textContent = "桌面服务已就绪";
    requestAnimationFrame(() => requestAnimationFrame(() => api.rendered()));
  } catch {
    $("output").textContent = "无法连接桌面服务，请检查 WebView2。";
  }
}, {once:true});
