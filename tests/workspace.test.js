const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../xdao/web/workspace.js"), "utf8");
const click = button => button.onclick({preventDefault() {}});

async function workspace(settings = {}) {
  const controls = {}, calls = [], notices = [];
  function $(selector) {
    if (selector === "#advanced input:invalid") return null;
    return controls[selector] ??= {
      elements: [], dataset: {}, close() {}, replaceChildren() {},
      reportValidity: () => true, removeAttribute(name) { delete this[name]; }
    };
  }
  $("#thread").value = "1001";
  $("#status").hidden = true;
  for (const name of ["until_thread_id", "until_floor", "until_post_id"]) {
    const cutoff = {name, type: "text", value: "", setCustomValidity(text) {this.validationMessage = text;}};
    $("#export").elements.push(cutoff);
    $("#export").elements[name] = controls["[name=" + name + "]"] = cutoff;
  }
  const api = {desktop: action => {
    calls.push(action);
    if (action === "init") return {result:{settings, targets:[]}};
    if (action === "poll") return {result:{events:[], running:false, done:500, total:500,
      message:"上次结果", warning:true, suggest_login:true}};
    return {result:{started:true, taskId:"1"}};
  }};
  const timers = new Set();
  const context = { $, window:{pywebview:{api}}, reading:null,
    setTimeout(fn) { timers.add(fn); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
    notify(text) { notices.push(text); $("#toast").hidden = false; },
    dismissNotice() { $("#toast").hidden = true; },
    focusRange(field) { field.focused = true; },
    icon() {}, formatChanged() {}, showActiveOptions() {}, tab() {}, showPreview() {} };
  await vm.runInNewContext(source + "\nconnect()", context);
  async function tick() {
    assert.equal(timers.size, 1);
    const [timer] = timers;
    timers.delete(timer);
    timer();
    await new Promise(setImmediate);
  }
  return {$, api, calls, notices, tick};
}

test("预览和导出保留截止条件原文，未设置的楼层留空", async () => {
  const {$, api} = await workspace({until_floor:0, until_post_id:"9007199254740993"});
  const fields = $("#export").elements;
  assert.equal(fields.until_floor.value, "");
  assert.equal(fields.until_post_id.value, "9007199254740993");
  fields.until_floor.value = "#120";
  fields.until_post_id.value = "No.12345678";
  const submissions = [];
  api.desktop = (action, data) => {
    submissions.push([action, data.options.until_floor, data.options.until_post_id]);
    return {error:"模拟拒绝"};
  };
  await click($("#preview"));
  await click($("#start"));
  assert.deepEqual(submissions, [["preview", "#120", "No.12345678"], ["export", "#120", "No.12345678"]]);
});

test("高级选项摘要区分楼层和回复号，修正后清除错误，填 0 不显示限制", () => {
  const controls = {};
  const $ = selector => controls[selector] ??= {
    elements:{}, addEventListener(type, handler) { this[type] = handler; },
    replaceChildren(...tags) { this.labels = tags.map(tag => tag.textContent); }
  };
  const fields = $("#export").elements;
  for (const name of ["include_hashes", "skip_existing", "use_cache", "merge_export", "max_pages",
                      "until_thread_id", "until_floor", "until_post_id"]) {
    fields[name] = {name, value:"", dataset:{limit:"1000000"}, validity:{valid:true},
      setCustomValidity(text) { this.validity.valid = !text; }};
  }
  fields.use_cache.checked = true;
  const context = {
    document:{documentElement:{dataset:{}}, querySelector:$, querySelectorAll:() => [], createElement:() => ({dataset:{}})},
    window:{addEventListener() {}}, matchMedia:() => ({matches:false})
  };
  const app = readFileSync(join(__dirname, "../xdao/web/app.js"), "utf8").replace("{{reader.css}}", '""');
  vm.runInNewContext(app + "\n" + source, context);
  fields.until_floor.value = "#120";
  fields.until_post_id.value = "No.12345678";
  context.showActiveOptions();
  assert.deepEqual($("#activeOptions").labels, ["到第 120 楼", "到 No.12345678"]);
  fields.until_floor.setCustomValidity("无效");
  context.showActiveOptions();
  assert.deepEqual($("#activeOptions").labels, ["截止楼层无效", "到 No.12345678"]);
  fields.until_floor.value = "＃０";
  $("#advanced").input({target:fields.until_floor});
  assert.deepEqual($("#activeOptions").labels, ["到 No.12345678"]);
});

for (const name of ["until_thread_id", "until_floor", "until_post_id"]) {
  test(name + " 更改后清除重登提示，迟到的错误不影响新输入", async () => {
    const {$, api} = await workspace();
    const field = $("#export").elements[name];
    await click($("#start"));
    assert.equal($("#relogin").hidden, false);
    field.value = "abc";
    field.oninput();
    assert.equal($("#relogin").hidden, true);
    api.desktop = () => ({field:name, error:"无效的截止条件"});
    const preview = click($("#preview"));
    field.value = "123";
    field.oninput();
    await preview;
    assert.equal(field.validationMessage, undefined);
    assert.equal(field.focused, undefined);
    field.value = "abc";
    await click($("#start"));
    assert.equal(field.validationMessage, "无效的截止条件");
    assert.equal(field.focused, true);
  });
}

for (const id of ["start", "preview"]) {
  test(id + " 等待启动确认时清空进度，拒绝后恢复上次结果", async () => {
    const {$, api, calls, notices} = await workspace();
    await click($("#start"));
    assert.equal($("progress").value, 500);
    assert.equal($("#relogin").hidden, false);
    let finish;
    api.desktop = action => {
      calls.push(action);
      if (!finish) return new Promise(resolve => { finish = resolve; });
      return {error:"重复请求"};
    };
    const task = click($("#" + id));
    assert.equal($("#status").hidden, false);
    assert.equal($("progress").hidden, false);
    assert.equal($("progress").value, undefined);
    assert.equal($("output").textContent, "正在准备…");
    assert.equal($("output").dataset.level, undefined);
    assert.ok($("#relogin").hidden && $("#cancel").hidden && $("#cancel").disabled);
    assert.ok($("#start").disabled && $("#preview").disabled);
    await click($("#start"));
    await click($("#cancel"));
    assert.deepEqual(calls, ["init", "export", "poll", id === "start" ? "export" : "preview"]);
    if (id === "preview") {
      $("#thread").value = "1002";
      $("#thread").oninput();
      assert.equal($("output").textContent, "正在准备…");
    }
    finish({error:"无法启动"});
    await task;
    assert.deepEqual(notices, ["无法启动"]);
    assert.equal($("output").textContent, id === "preview" ? "上次导出 · 上次结果" : "上次结果");
    assert.equal($("output").dataset.level, "warn");
    assert.equal($("#relogin").hidden, id === "preview");
    assert.ok($("progress").hidden && $("#cancel").hidden);
    assert.ok(!$("#start").disabled && !$("#preview").disabled && !$("#relogin").disabled);
  });
}

test("首次请求未获启动确认时不轮询，恢复初始状态", async () => {
  const {$, api, calls, notices} = await workspace();
  api.desktop = action => {
    calls.push(action);
    return {result:{started:false}};
  };
  await click($("#preview"));
  assert.deepEqual(calls, ["init", "preview"]);
  assert.equal(notices.length, 1);
  assert.ok($("#status").hidden && $("#cancel").hidden && !$("#start").disabled);
});

test("拒绝后立即重试只清除旧提示，新错误仍可见", async () => {
  const {$, api, notices} = await workspace();
  api.desktop = () => ({error:"首次失败"});
  await click($("#start"));
  assert.equal($("#toast").hidden, false);
  let finish;
  api.desktop = () => new Promise(resolve => { finish = resolve; });
  const task = click($("#preview"));
  assert.equal($("#toast").hidden, true);
  finish({error:"预览失败"});
  await task;
  assert.equal($("#toast").hidden, false);
  assert.deepEqual(notices, ["首次失败", "预览失败"]);
});

test("同步确认后可取消一次，任务结束后停止接受取消", async () => {
  const {$, api, calls} = await workspace();
  let finish;
  api.desktop = action => {
    calls.push(action);
    if (action === "poll") return new Promise(resolve => { finish = resolve; });
    return {result:{started:true, taskId:"1"}};
  };
  const task = click($("#start"));
  await new Promise(setImmediate);
  assert.ok(!$("#cancel").hidden && !$("#cancel").disabled);
  await click($("#cancel"));
  await click($("#cancel"));
  finish({result:{events:[], running:false, cancelled:true, message:"已取消"}});
  await task;
  await click($("#cancel"));
  assert.deepEqual(calls, ["init", "export", "poll", "cancel"]);
  assert.equal($("output").textContent, "已取消");
  assert.ok($("#cancel").hidden && !$("#start").disabled);
});

for (const error of [null, "取消请求失败"]) {
  test("任务先结束时，迟到的取消请求不会影响下一次预览（" + (error || "成功") + "）", async () => {
    const {$, api, calls, notices} = await workspace();
    let finishPoll, finishCancel, cancelTarget;
    api.desktop = (action, data) => {
      calls.push(action);
      if (action === "poll") return new Promise(resolve => {
        finishPoll = () => {
          resolve({result:{events:[], running:false, message:"已完成"}});
        };
      });
      if (action === "cancel") return new Promise(resolve => {
        finishCancel = () => {
          cancelTarget = data.taskId;
          resolve(error ? {error} : {result:null});
        };
      });
      return {result:{started:true, taskId:action === "export" ? "1" : "2"}};
    };
    const first = click($("#start"));
    await new Promise(setImmediate);
    const cancel = click($("#cancel"));
    finishPoll();
    await new Promise(setImmediate);
    assert.equal($("output").textContent, "已完成");
    assert.ok($("#cancel").hidden && $("progress").hidden);
    assert.ok(!$("#start").disabled && !$("#preview").disabled && !$("#watch").disabled);
    await first;
    const second = click($("#preview"));
    await new Promise(setImmediate);
    finishCancel();
    await cancel;
    assert.equal(cancelTarget, "1");
    assert.deepEqual(notices, []);
    assert.ok(!$("#cancel").hidden && !$("#cancel").disabled);
    finishPoll();
    await second;
    assert.deepEqual(calls, ["init", "export", "poll", "cancel", "preview", "poll"]);
  });
}

test("任务运行中取消请求失败，可再次取消并启动下一任务", async () => {
  const {$, api, calls, notices} = await workspace();
  let finishPoll, attempts = 0;
  api.desktop = action => {
    calls.push(action);
    if (action === "poll") return new Promise(resolve => { finishPoll = resolve; });
    if (action === "cancel" && ++attempts === 1) return Promise.reject(new Error("取消请求失败"));
    return {result:{started:true, taskId:"1"}};
  };
  const task = click($("#start"));
  await new Promise(setImmediate);
  await click($("#cancel"));
  assert.deepEqual(notices, ["取消请求失败"]);
  assert.ok(!$("#cancel").disabled && $("#start").disabled);
  await click($("#cancel"));
  assert.ok($("#cancel").disabled);
  finishPoll({result:{events:[], running:false, cancelled:true, message:"已取消"}});
  await task;
  assert.deepEqual(calls, ["init", "export", "poll", "cancel", "cancel"]);
  assert.ok(!$("#start").disabled && !$("#preview").disabled);
  const next = click($("#start"));
  await new Promise(setImmediate);
  finishPoll({result:{events:[], running:false, message:"导出完成"}});
  await next;
  assert.equal($("output").textContent, "导出完成");
  assert.equal($("#toast").hidden, true);
});

test("取消请求没有回应时能重试，迟到的错误不会撤销第二次取消", async () => {
  const {$, api, notices, tick} = await workspace();
  let finishPoll, finishCancel;
  const targets = [];
  api.desktop = (action, data) => {
    if (action === "poll") return new Promise(resolve => { finishPoll = resolve; });
    if (action === "cancel") {
      targets.push(data.taskId);
      if (targets.length === 1) return new Promise(resolve => { finishCancel = resolve; });
      return {result:null};
    }
    return {result:{started:true, taskId:"42"}};
  };
  const task = click($("#start"));
  await new Promise(setImmediate);
  const cancel = click($("#cancel"));
  assert.ok($("#cancel").disabled);
  await tick();
  await cancel;
  assert.match(notices[0], /超时/);
  assert.ok(!$("#cancel").disabled && $("#start").disabled);
  await click($("#cancel"));
  finishCancel({error:"旧请求失败"});
  await new Promise(setImmediate);
  assert.deepEqual(targets, ["42", "42"]);
  assert.ok($("#cancel").disabled);
  assert.equal(notices.length, 1);
  finishPoll({result:{events:[], running:false, cancelled:true, message:"已取消"}});
  await task;
  assert.ok(!$("#start").disabled);
});

test("长串优先显示页级百分比，回到按串计数后可启动新任务", async () => {
  const {$, api, tick} = await workspace();
  const states = [
    {progress:0, message:"开始读取"},
    {progress:73, message:"正在读取 65 / 100 页"},
    {progress:null},
    {running:false, done:3, message:"已完成"},
  ];
  api.desktop = action => action === "poll"
    ? {result:{events:[], running:true, done:1, total:3, ...states.shift()}}
    : {result:{started:true, taskId:"1"}};
  const task = click($("#start"));
  await new Promise(setImmediate);
  const bar = $("progress");
  assert.deepEqual([bar.value, bar.max], [0, 100]);
  await tick();
  assert.deepEqual([bar.value, bar.max], [73, 100]);
  assert.equal($("output").textContent, "正在读取 65 / 100 页");
  await tick();
  assert.deepEqual([bar.value, bar.max], [1, 3]);
  await tick();
  await task;
  assert.deepEqual([bar.value, bar.max], [3, 3]);
  api.desktop = action => action === "poll"
    ? {result:{events:[], running:false, message:"已完成"}}
    : {result:{started:true, taskId:"2"}};
  const next = click($("#start"));
  assert.equal(bar.value, undefined);
  await next;
});
