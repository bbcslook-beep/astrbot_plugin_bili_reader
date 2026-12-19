// Offline UI contract. Load the unmodified ES module, use its real demo backend,
// and add synthetic responses only for pagination, races and partial failures.
'use strict';

const assert = require('node:assert/strict');
const { resolveObjectURL } = require('node:buffer');
const fs = require('node:fs');
const path = require('node:path');

const root = path.join(__dirname, '..', 'views', 'settings');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const downloads = [];
const ids = new Map();
const tick = () => new Promise(resolve => setImmediate(resolve));
const checks = [];
let assertions = 0;
function equal(actual, expected) {
  assert.deepStrictEqual(actual, expected);
  assertions++;
}
function contains(actual, pattern) {
  assert.match(actual, pattern);
  assertions++;
}

class Element extends EventTarget {
  constructor(tag, text = '', className = '') {
    super();
    Object.assign(this, { tag, className, attrs: {}, children: [], disabled: false, value: '' });
    this.textContent = text;
  }
  get disabled() { return this._disabled; }
  set disabled(value) { this._disabled = Boolean(value); }
  get textContent() { return this.text + this.children.map(x => x.textContent).join(''); }
  set textContent(value) { this.text = String(value); this.children = []; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) { return this.attrs[name]; }
  append(...children) {
    for (const child of children) {
      child.parent = this;
      this.children.push(child);
    }
  }
  remove() { this.parent.children = this.parent.children.filter(x => x !== this); }
  replaceChildren(...children) { this.textContent = ''; this.append(...children); }
  closest(selector) { return selector === '#' + this.id ? this : this.parent?.closest(selector) ?? null; }
  querySelectorAll(selector) {
    const matches = selector === '[data-studio]'
      ? node => 'data-studio' in node.attrs : node => node.tag === selector;
    return this.children.flatMap(node => [...(matches(node) ? [node] : []), ...node.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  createTHead() { const node = new Element('thead'); this.append(node); return node; }
  createTBody() { const node = new Element('tbody'); this.append(node); return node; }
  click() {
    if (this.disabled) return;
    if (this.tag === 'a') downloads.push({ name: this.download, blob: resolveObjectURL(this.href) });
    else return this.onclick();
  }
  showModal() { this.open = true; }
  close(value) {
    assert.equal(this.open, true, 'a confirmation dialog must open first');
    const form = this.querySelector('form');
    assert.equal(form.getAttribute('method'), 'dialog');
    assert(form.querySelectorAll('button').some(b => b.value === value), 'missing dialog button ' + value);
    this.returnValue = value;
    this.open = false;
    this.dispatchEvent(new Event('close'));
  }
  focus() { document.activeElement = this; }
  scrollIntoView() { document.scrolled = this; }
}

// Construct just the element hierarchy and form defaults from the shipped HTML.
function buildDocument() {
  const doc = new Element('document');
  const stack = [doc];
  for (const match of html.matchAll(/<(\/?)([a-z][\w-]*)\b([^>]*)>/gi)) {
    const [, end, tag, attrs] = match;
    if (end) {
      assert.equal(stack.pop().tag, tag, 'unexpected closing tag ' + tag);
      continue;
    }
    const el = new Element(tag);
    for (const [, name, value] of attrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) {
      el.setAttribute(name, value ?? '');
    }
    el.hidden = 'hidden' in el.attrs;
    el.id = el.attrs.id;
    if (el.id) ids.set(el.id, el);
    el.value = el.attrs.value || '';
    const parent = stack.at(-1);
    if (tag === 'option' && (!parent.children.length || 'selected' in el.attrs)) parent.value = el.value;
    parent.append(el);
    if (tag === 'body') doc.body = el;
    if (!/^(input|img|br|hr|meta|link)$/.test(tag) && !attrs.endsWith('/')) stack.push(el);
  }
  doc.createElement = tag => new Element(tag);
  doc.getElementById = id => {
    assert(ids.has(id), 'missing DOM ID ' + id);
    return ids.get(id);
  };
  return doc;
}

async function test() {
  globalThis.document = buildDocument();
  globalThis.window = { matchMedia: () => ({ matches: true }) };
  // The module schedules revocation of blob URLs after 30 seconds. Do not make
  // Node wait for cleanup of in-memory test downloads before exiting.
  const timer = globalThis.setTimeout;
  globalThis.setTimeout = (...args) => timer(...args).unref();
  const sources = fs.readFileSync(path.join(root, 'sources.js'), 'base64');
  const source = Buffer.from(fs.readFileSync(path.join(root, 'studio.js'), 'utf8')
    .replace('./sources.js', 'data:text/javascript;base64,' + sources)).toString('base64');
  const { createStudio, studioDemo } = await import('data:text/javascript;base64,' + source);
  const get = document.getElementById;
  const text = id => get(id).textContent;
  const click = async id => { get(id).click(); await tick(); };
  const submit = async id => {
    const event = new Event('submit', { cancelable: true });
    get(id).onsubmit(event);
    equal(event.defaultPrevented, true);
    await tick();
  };
  const state = {
    version: '0.6.0',
    compatibility: {astrbot:'4.30.5',python:'3.12',verified:true,verified_versions:['4.29.1','4.30.5'],
      persona_api:'session',checks:{'人格选择':true}},
    settings: { enabled: true, visual_enabled: true, visual_sampling: 'scene', visual_frames_per_minute: 4 },
    tasks: [], account: { logged_in: true }, diagnostics: { ffmpeg: true },
    providers: { chat: [{ id: 'test' }], stt: [] },
  };
  const demo = studioDemo(state);
  const calls = [], feedback = [];
  let usable = false, refreshes = 0, backend = demo;
  const studio = createStudio({
    apiPost: async (route, data) => {
      calls.push({ route, ...data });
      return backend(route, data);
    },
    textNode: (...args) => new Element(...args),
    showFeedback: (message, error = false) => feedback.push({ message, error }),
    errorText: err => err.message,
    formatTime: value => 'T' + Math.floor(value),
    formatMediaBytes: value => value + ' B',
    refreshStatus: async () => { refreshes++; },
    isUsable: () => usable,
    status: () => state,
  });
  for (const detail of ['library', 'reader', 'usage']) {
    get(detail + '-tab').onclick = () => {
      document.dispatchEvent(Object.assign(new Event('bili-tab'), { detail }));
    };
  }
  equal(get('lib-refresh').disabled, true);
  await click('library-tab');
  equal(calls, []);
  usable = true;
  studio.sync();
  studio.refresh();
  await tick();
  equal(calls[0], { route: 'library', action: 'list', query: '', page: 1, page_size: 8, starred: false });
  equal(get('lib-list').children.length, 3);
  equal(text('lib-page'), '1 / 1');
  equal([get('lib-prev').disabled, get('lib-next').disabled], [true, true]);
  equal(get('lib-detail').hidden, false);
  const first = calls.at(-1).key;
  const initial = text('lib-title');
  contains(initial, /芯片/);
  checks.push('offline demo and connection gating');

  await click('lib-fav');
  equal(calls.at(-3), { route: 'library', action: 'star', key: first, starred: true });
  await click('lib-stars');
  equal(get('lib-stars').getAttribute('aria-pressed'), 'true');
  equal(get('lib-list').children.length, 2);
  get('lib-query').value = '  权重  ';
  await submit('lib-search');
  equal(calls.at(-2).query, '权重');
  equal(calls.at(-2).starred, true);
  contains(text('lib-title'), /注意力/);
  get('lib-query').value = '无匹配结果';
  await submit('lib-search');
  equal(get('lib-detail').hidden, true);
  contains(text('lib-list'), /没有符合条件/);
  studio.open(first);
  await tick();
  equal(text('lib-title'), initial);
  equal(get('lib-query').value, '');
  equal(get('lib-stars').getAttribute('aria-pressed'), 'false');
  checks.push('favorite, full-text filter, empty state and task link');

  get('lib-question').value = '  第一步是什么？ ';
  await submit('lib-ask');
  equal(calls.at(-1), { route: 'library', action: 'ask', key: first, question: '第一步是什么？' });
  contains(text('lib-answer'), /00:32/);
  await click('lib-outline');
  equal(get('lib-outline').disabled, true);
  equal(get('lib-chapters').hidden, false);
  contains(text('lib-outline-text'), /00:32/);
  await click('lib-md');
  await click('lib-srt');
  equal(downloads.map(d => d.name), ['demo.md', 'demo.srt']);
  contains(await downloads[0].blob.text(), /^# .*芯片/);
  contains(await downloads[1].blob.text(), /00:00:32,000 --> 00:01:04,000/);
  checks.push('grounded question, chapters and both download formats');

  await click('lib-pin');
  equal(get('lib-question').required, true);
  get('lib-list').children[1].click();
  await tick();
  const second = calls.at(-1).key;
  equal(first !== second, true);
  equal(document.activeElement.id, 'lib-paper');
  equal(get('lib-answer').hidden, true);
  equal(get('lib-question').value, '');
  equal(get('lib-question').required, false);
  contains(text('lib-reference'), /芯片/);
  await submit('lib-ask');
  equal(calls.at(-1), { route: 'library', action: 'compare', key: second, other_key: first, question: '' });
  contains(text('lib-answer'), /光刻[\s\S]*语境/);
  await click('lib-unpin');
  equal(get('lib-question').required, true);
  equal(get('lib-answer').hidden, true);
  checks.push('mobile focus and ordered two-video comparison');

  get('lib-remove').click();
  contains(text('studio-warn'), /注意力/);
  get('studio-dialog').close('cancel');
  await tick();
  equal(calls.filter(c => c.action === 'delete').length, 0);
  get('lib-remove').click();
  get('studio-dialog').close('ok');
  await tick();
  equal(calls.filter(c => c.action === 'delete').map(c => c.key), [second]);
  equal(text('lib-total'), '2');
  checks.push('cancel and confirm removing one local record');

  const segments = Array.from({ length: 65 }, (_, i) => ({
    start: i * 60, end: i * 60 + 5, text: i === 64 ? 'UniqueWORD' : '内容' + i,
  }));
  const rows = Array.from({ length: 9 }, (_, i) => ({
    ...demo('library', { action: 'detail', key: first }).item,
    title: '样本' + i, key: 'sample:' + i, page: i + 1, duration: 3900,
    segments, segment_count: segments.length, url: 'https://example.invalid/video?p=' + (i + 1),
  }));
  backend = (route, data) => {
    if (data.action === 'list') {
      const start = (data.page - 1) * data.page_size;
      return { ...data, total: rows.length, starred_count: 0, items: rows.slice(start, start + data.page_size) };
    }
    if (data.action === 'detail') return { item: rows.find(row => row.key === data.key) };
    throw new Error('unexpected test operation ' + route + '/' + data.action);
  };
  await click('lib-refresh');
  equal(get('lib-list').children.length, 8);
  equal(get('lib-next').disabled, false);
  await click('lib-next');
  equal(calls.at(-2).page, 2);
  equal(text('lib-page'), '2 / 2');
  equal(get('lib-list').children.length, 1);
  equal(text('lib-title'), '样本8');
  equal([get('lib-prev').disabled, get('lib-next').disabled], [false, true]);
  await click('lib-prev');
  equal(text('lib-title'), '样本0');
  await click('lib-next');
  rows.pop();
  await click('lib-refresh');
  equal(text('lib-page'), '1 / 1');
  equal(calls.slice(-3).map(x => x.page || x.action), [2, 1, 'detail']);
  checks.push('server pagination and recovery after the last page expires');

  equal(get('lib-segments').children.length, 60);
  await click('lib-more');
  equal(get('lib-segments').children.length, 65);
  equal(get('lib-more').hidden, true);
  get('lib-filter').value = ' uniqueword ';
  get('lib-filter').oninput();
  equal(get('lib-segments').children.length, 1);
  get('test-session').value = 'previous-session';
  const beforeJump = calls.length;
  get('lib-segments').querySelector('button').click();
  await tick();
  equal(get('video-url').value, rows[0].url);
  equal(get('test-session').value, '');
  contains(get('visual-question').value, /^01:04:00/);
  equal(document.activeElement.id, 'visual-question');
  equal(calls.length, beforeJump);
  checks.push('subtitle expansion, case-insensitive filter and safe jump to OCR');

  backend = demo;
  await click('library-tab');
  state.settings.enabled = false;
  studio.sync();
  equal(get('lib-send').disabled, true);
  equal(get('batch-form').querySelector('button').disabled, true);
  state.settings.enabled = true;
  studio.sync();
  get('batch-urls').value = 'BV1xx411c7mD\n'.repeat(21);
  await submit('batch-form');
  equal(calls.some(c => c.route === 'batch'), false);
  contains(feedback.at(-1).message, /1–20/);
  get('batch-urls').value = '  BV1xx411c7mD \r\n\nBV1xx411c7mF ';
  await submit('batch-form');
  equal(calls.at(-1), { route: 'batch', urls: ['BV1xx411c7mD', 'BV1xx411c7mF'] });
  equal(state.tasks.map(t => t.status), ['queued', 'queued']);
  equal(get('batch-urls').value, '');
  backend = () => ({ tasks: [{ id: 'accepted' }], skipped: [{ line: 2, reason: '无效链接' }] });
  get('batch-urls').value = 'BV1xx411c7mD\nerror';
  await submit('batch-form');
  equal(get('batch-urls').value, 'error');
  contains(text('batch-result'), /第 2 行.*无效链接/);
  equal(refreshes, 2);
  checks.push('disabled state, batch limit, trimming and retaining failed lines');

  let release;
  backend = () => new Promise(resolve => { release = resolve; });
  get('lib-refresh').click();
  equal(get('lib-refresh').disabled, true);
  studio.forget();
  release({ items: rows, total: 8, page: 1, page_size: 8 });
  await tick();
  equal(get('lib-detail').hidden, true);
  equal(text('lib-list'), '');
  equal(text('lib-title'), '');
  equal(text('lib-total'), '0');
  equal(text('lib-page'), '');
  contains(text('lib-stars'), /标星 0$/);
  equal(get('batch-urls').value, '');
  equal(get('lib-refresh').disabled, false);
  checks.push('account switch invalidates pending library responses');

  backend = demo;
  await click('usage-tab');
  equal(calls.at(-1), { route: 'usage', days: 7, clear: false });
  equal(get('usage-cards').children.length, 4);
  contains(text('usage-cards'), /1,320/);
  contains(text('usage-health'), /已登录.*FFmpeg可用.*2 等待中.*智能采样/);
  contains(text('usage-health'), /AstrBot4.30.5.*Python3.12.*会话配置/);
  contains(text('host-result'), /基础接口检查通过.*已做加载测试/);
  await click('host-export');
  equal(downloads.at(-1).name, 'bili-environment.json');
  equal(JSON.parse(await downloads.at(-1).blob.text()),
    {plugin: state.version, host: state.compatibility, ffmpeg: true, local_whisper: false});
  state.compatibility.verified = false;
  state.compatibility.checks['人格选择'] = false;
  studio.sync();
  contains(text('host-result'), /请核对接口.*人格选择.*尚未做加载测试/);
  checks.push('host checks, untested versions and a separate environment export');
  contains(text('usage-table'), /BV1xx411c7mD.*4 \/ 12/);
  for (const [view, pattern] of [['providers', /图片转述.*演示模型/], ['recent', /调用时间与用途.*图片转述/]]) {
    get('usage-view').value = view;
    get('usage-view').onchange();
    contains(text('usage-table'), pattern);
  }
  await click('usage-export');
  equal(downloads.at(-1).name, 'bili-usage-7d.json');
  equal(JSON.parse(await downloads.at(-1).blob.text()).stats.total, 1320);
  checks.push('health checks, video/provider/recent usage tables and JSON export');

  backend = (route, data) => data.days === 1
    ? new Promise(resolve => { release = resolve; }) : demo(route, data);
  get('usage-days').value = '1';
  const oldRequest = get('usage-days').onchange();
  get('usage-days').value = '30';
  await get('usage-days').onchange();
  release({ days: 1, stats: { total: 999 } });
  await oldRequest;
  contains(text('usage-cards'), /1,320/);
  await click('usage-export');
  equal(downloads.at(-1).name, 'bili-usage-30d.json');
  checks.push('late response cannot overwrite a newer usage period');

  backend = (route, data) => {
    const report = demo(route, data);
    Object.assign(report.stats, { total: null, prompt: null, output: null, reported: 0 });
    return report;
  };
  await click('usage-refresh');
  contains(text('usage-cards'), /已报告 token—0 次带总用量/);
  contains(text('usage-table'), /———4 \/ 12/);
  checks.push('unknown token counts stay distinct from zero');

  backend = demo;
  get('usage-reset').click();
  contains(text('studio-warn'), /所有周期/);
  get('studio-dialog').close('cancel');
  await tick();
  equal(calls.some(c => c.clear), false);
  get('usage-reset').click();
  studio.forget();
  if (get('studio-dialog').open) get('studio-dialog').close('ok');
  await tick();
  equal(calls.some(c => c.clear), false);
  equal(get('usage-export').disabled, true);
  equal(text('usage-table'), '');
  equal(text('usage-cards'), '');
  equal(text('usage-note'), '');
  await click('usage-tab');
  get('usage-reset').click();
  get('studio-dialog').close('ok');
  await tick();
  equal(calls.filter(c => c.clear), [{ route: 'usage', days: 30, clear: true }]);
  equal(get('usage-reset').disabled, true);
  contains(text('usage-table'), /没有对应记录/);
  await click('library-tab');
  equal(text('lib-total'), '2');
  equal(feedback.filter(f => f.error).length, 1); // only the intentional 21-row validation error
  checks.push('cancel, invalidate and confirm clearing usage without losing videos');
  console.log(JSON.stringify({ checks, passed: checks.length, assertions, realBrowser: false }));
}

// An accidentally unresolved Promise should not make a CI run pass.
process.exitCode = 1;
test().then(() => { process.exitCode = 0; }).catch(error => {
  console.error(String(error.stack).replace(/data:text\/javascript;base64,[\w+/=]+/g, 'studio.js'));
  process.exitCode = 1;
});
