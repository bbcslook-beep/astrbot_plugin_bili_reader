const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const sourceRoot = path.join(__dirname, '..', 'views', 'settings');
const html = fs.readFileSync(path.join(sourceRoot, 'index.html'), 'utf8');
const elements = new Map();
class Element {
  constructor(tag = 'div', id = '', type = '') { this.tagName = tag; this.id = id; this.type = type; this.children = []; this.options = []; this.dataset = {}; this.handlers = {}; this.classList = { toggle() {}, add() {}, remove() {} }; this.style = {}; this.hidden = false; this.checked = false; this._value = ''; }
  get value() { return this._value; }
  set value(value) { this._value = String(value ?? ''); }
  addEventListener(name, callback) { this.handlers[name] = callback; }
  append(...nodes) { for (const node of nodes) this.children.push(...(node.tagName === '#fragment' ? node.children : [node])); }
  replaceChildren(...nodes) { this.children = []; this.options = []; this.append(...nodes); if (this.tagName === 'select') this.options = [...this.children]; }
  add(option) { this.options.push(option); }
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  hasAttribute() { return false; }
  querySelectorAll() { return []; }
  closest() { return null; }
  focus() {}
}
for (const match of html.matchAll(/<([a-z][a-z0-9-]*)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
  const [, tag, attrs, id] = match;
  const type = attrs.match(/\btype="([^"]+)"/)?.[1] || (tag === 'select' ? 'select-one' : '');
  elements.set(id, new Element(tag, id, type));
}
const document = { getElementById: id => { if (!elements.has(id)) throw new Error('Missing DOM id: ' + id); return elements.get(id); }, querySelectorAll: () => [], querySelector: () => null, createElement: tag => new Element(tag), createDocumentFragment: () => new Element('#fragment'), addEventListener() {}, hidden: false };
const context = vm.createContext({ document, window: {addEventListener() {}}, location: {search: ''}, Option: class {constructor(text, value) { this.text = text; this.value = value; }}, URL, URLSearchParams, createDigestWorkspace: () => ({updateAvailability() {},setContext() {}}), createDigestDemo: () => ({}), console, setTimeout, clearTimeout });
const source = fs.readFileSync(path.join(sourceRoot, 'app.js'), 'utf8').replace(/^import[^\n]*\n/, '').replace(/\binitialize\(\);\s*$/, '');
vm.runInContext(source, context);
vm.runInContext('applySettings(DEFAULTS); updateControls();', context);
assert.equal(elements.get('visual_frames_per_minute').value, '4');
assert.equal(elements.get('visual_max_frames').value, '24');
assert.equal(elements.get('visual_auto_enabled').checked, true);
assert.equal(elements.get('visual_source').value, 'video');
assert.equal(elements.get('visual_frame_width').value, '1920');
assert.match(elements.get('visual-quality-hint').textContent, /FFmpeg/);
assert.match(elements.get('visual-sampling-hint').textContent, /30秒目标2帧，1分钟4帧，3分钟12帧，10分钟24帧/);
vm.runInContext('renderStatus({settings:{...DEFAULTS,visual_max_frames:4}});', context);
assert.equal(elements.get('visual_max_frames').value, '4');
assert.equal(elements.get('visual_frames_per_minute').value, '4');
vm.runInContext('usable=true; renderStatus({settings:{...DEFAULTS,visual_auto_enabled:false,visual_max_frames:4}});', context);
assert.equal(elements.get('visual_auto_enabled').checked, false);
assert.match(elements.get('visual-hint').textContent, /自动判断已关闭/);
elements.get('visual_frames_per_minute').value = '12';
elements.get('visual_max_frames').value = '64';
vm.runInContext('dirty=true; renderStatus({settings:{...DEFAULTS,visual_max_frames:4}});', context);
assert.equal(elements.get('visual_frames_per_minute').value, '12');
assert.equal(elements.get('visual_max_frames').value, '64');
assert.equal(elements.get('visual_auto_enabled').checked, false);
const patch = vm.runInContext('collectSettings()', context);
assert.equal(patch.visual_frames_per_minute, 12);
assert.equal(patch.visual_max_frames, 64);
assert.equal(patch.visual_auto_enabled, false);
elements.get('visual_auto_enabled').checked = true;
assert.equal(vm.runInContext('collectSettings()', context).visual_auto_enabled, true);
context.testFrames = Array.from({length:64}, (_, i) => ({timestamp: i*5,image_url:'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jP00AAAAASUVORK5CYII='}));
vm.runInContext('renderVisualResult({frames:testFrames,sampling:{mode:"overview",requested_density:12,limit_applied:true},note:"离线DOM验证"})', context);
assert.equal(elements.get('visual-frame-list').children.length, 64);
assert.match(elements.get('visual-result-note').textContent, /实际显示 64 帧/);
assert.match(elements.get('visual-result-note').textContent, /已达到单次总上限/);
elements.get('visual_max_frames').value = '65';
assert.throws(() => vm.runInContext('collectSettings()', context), /64/);
assert.match(html, /概览采样密度 <span>帧\/分钟/);
assert.match(html, /单次总上限 <span>帧\/次/);
vm.runInContext('dirty=false; renderStatus({settings:{...DEFAULTS,visual_source:"storyboard",visual_frame_width:1280}});', context);
assert.equal(elements.get('visual_source').value, 'storyboard');
assert.equal(elements.get('visual_frame_width').value, '1280');
assert.match(elements.get('visual-quality-hint').textContent, /不是480p视频/);
elements.get('visual_source').value = 'video';
vm.runInContext('dirty=true; renderStatus({settings:{...DEFAULTS,visual_source:"storyboard"}});', context);
assert.equal(elements.get('visual_source').value, 'video');
assert.equal(vm.runInContext('collectSettings()', context).visual_source, 'video');
context.qualityFrames = [{timestamp:30,source:'video',width:1920,height:1080,image_url:context.testFrames[0].image_url}];
vm.runInContext('renderVisualResult({frames:qualityFrames,note:"实际视频解码"})', context);
const qualityCaption = elements.get('visual-frame-list').children[0].children[1];
assert.match(qualityCaption.textContent, /视频解码 · 1920×1080 像素/);
assert.match(qualityCaption.children[0].download, /\.png$/);
assert.equal(qualityCaption.children[0].href, context.qualityFrames[0].image_url);
context.qualityFrames = [{timestamp:1,image_url:'javascript:alert(1)',width:1920,height:1080}];
assert.throws(() => vm.runInContext('renderVisualResult({frames:qualityFrames})', context), /没有收到可显示的采样画面/);
context.diagnosticTasks = [{id:'offline-failed',status:'failed',stage:'读取视频信息',error:'获取视频信息失败（B站错误码 -404）：可能受访问地区限制。',url:'https://b23.tv/DQI5ghD',publish_result:false}];
vm.runInContext('renderTasks(diagnosticTasks,true)', context);
const failedChildren = elements.get('task-list').children[0].children;
assert(failedChildren.some(node => node.textContent === '失败阶段：读取视频信息'));
assert(failedChildren.some(node => node.textContent.includes('B站错误码 -404')));
context.diagnosticTasks[0].stage = '处理失败';
vm.runInContext('renderTasks(diagnosticTasks,true)', context);
assert(!elements.get('task-list').children[0].children.some(node => node.textContent.startsWith('失败阶段：')));
console.log(JSON.stringify({checks:['new defaults 4/min and 24/call','old saved cap4 retained','missing density defaults4','dirty status refresh preserves edits','collect saves density12 cap64','64 returned frames rendered','sampling limit note visible','cap65 rejected','units and labels','auto visual defaults on','saved off restored and explained','dirty refresh preserves auto switch','collect saves auto on/off','quality defaults video1920','saved economy and1280 restored','dirty refresh preserves source','actual source and dimensions displayed','download original model image','unsafe image sources rejected','failed task displays real stage and safe upstream code','legacy generic failed stage not duplicated'],passed:21,realBrowser:false}));
