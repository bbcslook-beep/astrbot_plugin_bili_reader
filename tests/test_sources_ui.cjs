// Offline view test. Exercise the real event handlers, preview and a partial batch result.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag, text="", css="") {
    this.tag = tag;
    this.textContent = text;
    this.className = css;
    this.children = [];
    this.value = "";
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(key, value) { this[key] = value; }
  descendants() { return this.children.flatMap(child => [child, ...child.descendants()]); }
  querySelectorAll(selector) {
    return this.descendants().filter(child => selector.split(",").includes(child.tag));
  }
}
const root = new Element("section");
const context = {document:{getElementById(id) {
  assert.equal(id, "sources-panel");
  return root;
}}};
const source = fs.readFileSync(path.join(__dirname, "../views/settings/sources.js"), "utf8");
vm.runInNewContext(source.replace(/^export function /gm, "function "), context);
const get = name => {
  const el = root.descendants().find(item => item.id === "source-" + name);
  assert.ok(el, name);
  return el;
};
const boxes = () => get("list").querySelectorAll("input");
const click = el => {
  assert.equal(el.disabled, false);
  return el.onclick();
};
const submit = () => get("form").onsubmit({preventDefault() {}});
const select = (type, input="") => {
  get("kind").value = type;
  get("kind").onchange();
  if (input) {
    get("value").value = input;
    get("value").oninput();
  }
};
const check = index => {
  const box = boxes()[index];
  assert.equal(box.disabled, false);
  box.checked = !box.checked;
  box.onchange();
};

async function tests() {
  const requests = [], batches = [];
  let usable = true, enabled = true;
  let respond = context.sourceDemo;
  let enqueue = urls => ({tasks:urls, skipped:[]});
  const ui = context.createSourceBrowser({
    apiPost(endpoint, body) {
      assert.equal(endpoint, "sources");
      requests.push(body);
      return respond(body);
    },
    textNode:(...args) => new Element(...args),
    isUsable:() => usable, status:() => ({settings:{enabled}}),
    errorText:err => err.message,
    async run(fn) {
      ui.sync(true);
      try { await fn(() => true); }
      finally { ui.sync(false); }
    },
    async batch(urls, valid) {
      assert.equal(valid(), true);
      batches.push(Array.from(urls));
      return enqueue(urls);
    },
  });

  assert.equal(get("kind").children.length, 6);
  assert.equal(get("load").disabled, true);
  assert.equal(get("results").hidden, true);
  select("up", "123");
  assert.equal(requests.length, 0);
  await submit();
  assert.equal(requests[0].value, "123");
  assert.equal(boxes().length, 20);
  check(1);
  await click(get("next"));
  assert.equal(boxes().length, 3);
  assert.equal(get("next").disabled, true);
  check(0);
  await click(get("prev"));
  assert.equal(boxes()[1].checked, true);
  click(get("all"));
  assert.equal(get("chosen").children.length, 20);
  assert.equal(boxes()[19].disabled, true);
  click(get("all"));
  assert.equal(get("chosen").children.length, 1);
  click(get("chosen").querySelectorAll("button")[0]);
  assert.equal(get("import").disabled, true);

  select("parts", "BV1xx411c7mD");
  await submit();
  check(0);
  check(2);
  enqueue = () => ({tasks:[{}], skipped:[{line:2, reason:"队列已满"}]});
  await click(get("import"));
  assert.match(batches[0][0], /\?p=1$/);
  assert.match(batches[0][1], /\?p=3$/);
  assert.equal(boxes()[0].checked, false);
  assert.equal(boxes()[2].checked, true);
  assert.match(get("result").textContent, /P3.*队列已满/);
  enqueue = () => { throw new Error("请求失败"); };
  await click(get("import"));
  assert.match(get("result").textContent, /请求失败/);
  assert.equal(boxes()[2].checked, true);
  enqueue = urls => ({tasks:urls, skipped:[]});
  await click(get("import"));
  assert.deepEqual(batches[2], [batches[0][1]]);
  assert.equal(get("footer").hidden, true);

  select("folders");
  await submit();
  assert.equal(boxes().length, 0);
  assert.equal(get("list").children.length, 2);
  await click(get("list").children[1]);
  assert.equal(requests.at(-1).action, "favorites");
  assert.equal(requests.at(-1).value, "2");
  assert.equal(boxes().length, 5);
  check(0);
  await click(get("back"));
  assert.equal(requests.at(-1).action, "folders");
  for (const type of ["later", "hot", "weekly"]) {
    const before = requests.length;
    select(type);
    assert.equal(requests.length, before);
    assert.equal(get("value").hidden, true);
    await submit();
    assert.equal(requests.at(-1).action, type);
    assert.equal(boxes()[0].checked, true); // Same first video in all demo lists.
  }
  click(get("clear"));
  assert.equal(boxes()[0].checked, false);
  usable = false;
  ui.sync();
  assert.equal(get("kind").disabled, true);
  usable = true;
  enabled = false;
  ui.sync();
  assert.equal(get("load").disabled, true);
  enabled = true;
  ui.sync();

  select("later");
  respond = () => { throw new Error("请先登录"); };
  await submit();
  assert.match(get("result").textContent, /请先登录/);
  let finish;
  respond = body => new Promise(resolve => { finish = () => resolve(context.sourceDemo(body)); });
  const pending = submit();
  assert.equal(get("load").disabled, true);
  ui.forget();
  finish();
  await pending;
  assert.equal(get("results").hidden, true);
  assert.equal(get("result").textContent, "");
  assert.equal(get("kind").value, "up");
  assert.equal(get("value").value, "");
  assert.equal(get("list").children.length, 0);

  select("hot");
  respond = context.sourceDemo;
  await submit();
  check(1);
  enqueue = () => new Promise(resolve => { finish = () => resolve({tasks:[{}], skipped:[]}); });
  const importing = click(get("import"));
  assert.equal(get("import").disabled, true);
  ui.forget();
  finish();
  await importing;
  assert.equal(get("chosen").children.length, 0);
  assert.equal(get("result").textContent, "");
  assert.equal(get("footer").hidden, true);
  console.log("Source browsing, paging, selective imports and account reset passed.");
}

tests().catch(err => { console.error(err); process.exitCode = 1; });
