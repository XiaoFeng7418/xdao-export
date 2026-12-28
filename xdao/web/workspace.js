const cutoffFields = ["until_thread_id","until_floor","until_post_id"];
async function request(action, data = {}) {
  const reply = await window.pywebview.api.desktop(action, data);
  if (reply.error) {
    const cutoff = cutoffFields.includes(reply.field) && $("#export").elements[reply.field];
    if (cutoff && cutoff.value === data.options?.[reply.field]) {
      cutoff.setCustomValidity(reply.error);
      showActiveOptions();
      focusRange(cutoff);
    }
    throw Error(reply.error);
  }
  return reply.result;
}
const report = error => notify(error.message || "操作未完成，请重试。");
function bind(id, handler) {
  $("#" + id).onclick = async event => {
    event.preventDefault();
    try { await handler(); } catch (error) { report(error); }
  };
}
function values(form) {
  const result = {};
  for (const input of $(form).elements) {
    if (!input.name || input.type === "radio" && !input.checked) continue;
    if (input.type === "checkbox") result[input.name] = input.checked;
    else if (input.name === "max_pages") result[input.name] = pageLimit(input);
    else if (input.type === "number" && !input.name.startsWith("pdf_")) result[input.name] = Number(input.value);
    else result[input.name] = input.value;
  }
  return result;
}
function populate(form, prefs) {
  for (const input of $(form).elements) {
    if (!input.name || !(input.name in prefs)) continue;
    const value = prefs[input.name];
    if (input.type === "checkbox") input.checked = value;
    else if (input.type === "radio") input.checked = input.value === value;
    else if (cutoffFields.includes(input.name) && String(value) === "0") input.value = "";
    else input.value = value;
  }
}
function destination(path) {
  $("#folder").title = path;
  $("#folder span").textContent = path;
}
function listTargets(labels) {
  const list = $("#targets");
  list.replaceChildren();
  labels.forEach((label,index) => {
    const row = document.createElement("li");
    row.className = "row";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "quiet";
    remove.title = `移除 ${label}`;
    remove.setAttribute("aria-label", remove.title);
    remove.append(icon("trash"));
    remove.onclick = () => editList("remove",{index}).catch(report);
    row.append(label,remove);
    list.append(row);
  });
  $("#once").disabled = $("#loop").disabled = $("#saveWatch").disabled = !labels.length;
}
async function editList(action, data) {
  const response = await request(action,data);
  if (response?.targets) listTargets(response.targets);
  if (response?.note) notify(response.note);
}
function filterLog(row) {
  const level = $("#level").value;
  row.hidden = level !== "all" && ![level,"error"].includes(row.dataset.level);
}
function appendLog(events) {
  const list = $("#logs");
  const pinned = list.scrollHeight - list.scrollTop - list.clientHeight < 32;
  const chunk = document.createDocumentFragment();
  for (const [,stamp,level,text] of events) {
    const row = document.createElement("li"), time = document.createElement("time");
    row.dataset.level = level;
    time.textContent = stamp;
    row.append(time,text);
    filterLog(row);
    chunk.append(row);
  }
  list.append(chunk);
  while (list.children.length > 500) list.firstChild.remove();
  if (pinned) list.scrollTop = list.scrollHeight;
}
function disableControls(active) {
  for (const id of ["start","import","preview","watch","folder","settings","account","open","login","relogin","classic","save","cacheFolder"]) {
    $("#"+id).disabled = active;
  }
}
function lock(active) {
  disableControls(active);
  $("#cancel").hidden = $("#cancel").disabled = true;
  $("progress").hidden = !active;
}
let prefs;
let revision = 0;
let retry = null;
let currentTaskId = null;
function checkRetryTarget() {
  if (!retry) return;
  const fields = $("#export").elements;
  if (retry.text === $("#thread").value && cutoffFields.every(name => retry.options[name] === fields[name].value)) return;
  $("#relogin").hidden = true;
  $("output").textContent = "上次导出 · " + retry.message;
  retry = null;
}
function showAccount() {
  const label = prefs.temporary_login ? "本次登录" : prefs.signed_in ? "已配置登录" : "登录 X 岛";
  $("#account").replaceChildren(icon("person"),label);
  $("#account").title = prefs.signed_in ? "重新登录 X 岛" : "打开 X 岛登录窗口";
  $("#login").replaceChildren(icon("person"),prefs.signed_in ? "重新登录 X 岛" : "登录 X 岛");
}
async function login() {
  if ($("#account").disabled) return;
  disableControls(true);
  $("#theme").disabled = true;
  try {
    const status = await request("login");
    if (!status) return;
    Object.assign(prefs,status);
    showAccount();
    invalidate();
    if (!$("#relogin").hidden) {
      $("#relogin").hidden = true;
      focusReader(false);
      $("output").textContent = retry.message + "。请核对选项，在同一窗口点「开始导出」重试。";
    }
    notify(status.temporary_login ? "本次登录仅在当前窗口有效" : "饼干已用明文保存在本机");
  } finally {
    disableControls(false);
    $("#theme").disabled = false;
  }
}
function invalidate() {
  revision++;
  checkRetryTarget();
  if (reading) showPreview(null);
}
function payload() {
  showActiveOptions();
  const invalid = $("#advanced input:invalid");
  if (invalid) {
    focusRange(invalid);
    throw Error(invalid.validationMessage);
  }
  return {text:$("#thread").value,options:values("#export")};
}
async function beginTask(kind, data) {
  dismissNotice();
  const status = $("#status"), output = $("output"), relogin = $("#relogin");
  const previous = {hidden:status.hidden, message:output.textContent, level:output.dataset.level,
    reloginHidden:relogin.hidden, retry};
  retry = null;
  relogin.hidden = true;
  status.hidden = false;
  delete output.dataset.level;
  output.textContent = "正在准备…";
  $("progress").removeAttribute("value");
  try {
    const result = await request(kind,data);
    if (!result?.started || !result.taskId) throw Error("任务未启动，请重试。");
    return result.taskId;
  } catch (error) {
    status.hidden = previous.hidden;
    output.textContent = previous.message;
    if (previous.level) output.dataset.level = previous.level;
    relogin.hidden = previous.reloginHidden;
    retry = previous.retry;
    checkRetryTarget();
    throw error;
  }
}
async function start(kind) {
  if ($("#start").disabled) return;
  const watching = kind === "once" || kind === "watch";
  const data = watching
    ? {options:{...values("#watches"),use_cache:$("[name=use_cache]").checked}}
    : payload();
  if (!$(watching ? "#watches" : "#export").reportValidity()) return;
  const version = revision;
  lock(true);
  try {
    currentTaskId = await beginTask(kind,data);
    $("#monitor").close();
    tab(kind !== "preview");
    if (kind === "preview") showPreview(null);
    $("#cancel").textContent = kind === "watch" ? "停止监控" : "取消";
    $("#cancel").hidden = $("#cancel").disabled = false;
    let after = 0;
    for (;;) {
      const state = await request("poll", {after});
      if (state.events.length) {
        appendLog(state.events);
        after = state.events.at(-1)[0];
      }
      if (state.directory) destination(state.directory);
      if (state.workers) {
        prefs.page_workers = state.workers;
        $("[name=page_workers]").value = state.workers;
      }
      $("output").textContent = state.running && $("#cancel").disabled
        ? "正在停止…" : state.message;
      if (state.progress != null) {
        $("progress").max = 100;
        $("progress").value = state.progress;
      } else if (state.total) {
        $("progress").max = state.total;
        $("progress").value = state.done;
      }
      if (!state.running) {
        if (kind === "export" && state.suggest_login && !state.cancelled && !state.failed) {
          retry = {text:data.text,options:data.options,message:state.message};
          $("#relogin").hidden = false;
          checkRetryTarget();
        }
        if (state.failed) $("output").dataset.level = "error";
        else if (state.incomplete || state.warning) $("output").dataset.level = "warn";
        if (kind === "preview" && !state.failed && !state.cancelled) {
          if (state.preview && revision === version) showPreview(state.preview);
          $("#status").hidden = true;
        }
        if (state.failed) tab(true);
        break;
      }
      await new Promise(resolve => setTimeout(resolve,kind === "watch" ? 900 : 220));
    }
  } finally {
    currentTaskId = null;
    lock(false);
  }
}
async function cancelTask() {
  const button = $("#cancel"), taskId = currentTaskId;
  if (!taskId || button.hidden || button.disabled) return;
  button.disabled = true;
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(Error("取消请求超时，请重试。")), 5000);
  });
  try {
    await Promise.race([request("cancel", {taskId}), timeout]);
  } catch (error) {
    if (taskId !== currentTaskId) return;
    button.disabled = false;
    report(error);
  } finally {
    clearTimeout(timer);
  }
}
async function connect() {
  const initial = await request("init");
  prefs = initial.settings;
  mode = prefs.appearance;
  for (const form of ["#export","#prefs","#watches"]) populate(form,prefs);
  formatChanged();
  destination(initial.directory);
  listTargets(initial.targets);
  if (initial.note) {
    appendLog([[0, new Date().toLocaleTimeString(), "warn", initial.note]]);
    notify(initial.note);
  }
  $("#version").textContent = `X岛串导出 · v${initial.version}`;
  showAccount();
  $("#thread").oninput = invalidate;
  for (const name of ["scope","include_hashes",...cutoffFields]) $(`[name=${name}]`).oninput = invalidate;
  $("#preferences").onclose = () => populate("#prefs",{...prefs,appearance:mode});
  $("#level").onchange = () => all("#logs li").forEach(filterLog);
  bind("clear",() => $("#logs").replaceChildren());
  bind("save", async () => {
    if (!$("#prefs").reportValidity()) return;
    const {appearance,...options} = values("#prefs");
    await request("preferences",{options,mode:appearance});
    prefs = {...prefs,...options};
    mode = appearance;
    await applyTheme();
    $("#preferences").close();
    notify("设置已保存");
  });
  bind("cacheFolder",async () => {
    const path = await request("cacheFolder");
    if (path) $("[name=cache_dir]").value = path;
  });
  bind("folder",async () => destination(await request("folder")));
  bind("open",() => request("open"));
  bind("classic",() => request("classic"));
  for (const id of ["account","login","relogin"]) bind(id,login);
  bind("import",async () => {
    const text = await request("import");
    if (text) {
      const field = $("#thread");
      const combined = [field.value.trim(),text].filter(Boolean).join("\n");
      if (combined.length > field.maxLength) throw Error("清单过长，请分批导入。");
      field.value = combined;
      invalidate();
    }
  });
  bind("add",() => editList("add",payload()));
  for (const id of ["saveWatch","loadWatch"]) bind(id,() => editList(id));
  for (const [id,kind] of Object.entries({start:"export",preview:"preview",once:"once",loop:"watch"})) bind(id,() => start(kind));
  bind("cancel",cancelTask);
  lock(false);
}
