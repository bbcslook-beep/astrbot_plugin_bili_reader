// Exercise the offline preview and the actual download path without a browser or network access.
"use strict";
const assert = require("node:assert/strict");
const { resolveObjectURL } = require("node:buffer");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "..", "views", "settings");
const source = fs.readFileSync(path.join(root, "digests.js"), "utf8");
const downloads = [];
const context = {
  document: {
    body: { append() {} },
    createElement(tag) {
      assert.equal(tag, "a");
      return {
        click() { downloads.push({ name: this.download, blob: resolveObjectURL(this.href) }); },
        remove() {},
      };
    },
  },
  URL, Blob,
  setTimeout(fn) { fn(); },
};
vm.runInNewContext(source.replace(/^export function /gm, "function "), context);

async function checkReports() {
  const target = "qq:GroupMessage:101";
  const demo = context.createDigestDemo([{ umo: target }]);
  const subscription = demo.get("digests").subscriptions[0];
  assert.equal(subscription.allow_visual, false);
  assert.equal(subscription.report_format, "full");
  assert.equal(subscription.writing_style, "");
  Object.assign(subscription, { report_format: "brief", writing_style: "私人偏好", allow_visual: true });
  demo.post("subscriptions/save", { subscription });
  const { run } = demo.post("subscriptions/run", { id: subscription.id, preview: true });
  assert.equal(run.preview, true);
  assert.equal(run.delivery.length, 0);
  assert.match(run.report, /仅稀疏采样画面.*00:26/);
  assert.doesNotMatch(run.report, /评分：/);
  run.report += "\n内容：<iframe> ![外部图片](https://example.invalid/image)\n";
  context.downloadReport(run);
  assert.equal(downloads.length, 1);
  const [{ name, blob }] = downloads;
  assert.equal(name, "bili-digest-" + run.id + ".md");
  assert.match(blob.type, /^text\/markdown/);
  const text = await blob.text();
  assert.match(text, /^# /);
  assert.match(text, /## 1\. /);
  assert.match(text, /\[在 B 站观看\]\(https:\/\/www\.bilibili\.com\/video\/BV1xx411c7mD\)/);
  assert.match(text, /采样时刻：00:26/);
  assert.doesNotMatch(text, /<iframe>|!\[外部图片\]|私人偏好|qq:GroupMessage/);
  assert.equal(demo.get("digests").runs[0].delivery.length, 0);
  const full = context.reportMarkdown("一份旧日报\nhttps://www.bilibili.com/video/BV1xx411c7mD?p=1\n评分：89/100");
  assert.match(full, /\?p=1\)/);
  assert.match(full, /评分：89\/100/);
  console.log("Digest preview and Markdown download passed.");
}

checkReports().catch(error => { console.error(error); process.exitCode = 1; });
