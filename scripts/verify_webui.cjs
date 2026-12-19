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
  getContext() { return {fillRect() {}, fillText() {}}; }
  toDataURL() { return 'data:image/jpeg;base64,YQ=='; }
}
for (const match of html.matchAll(/<([a-z][a-z0-9-]*)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
  const [, tag, attrs, id] = match;
  const type = attrs.match(/\btype="([^"]+)"/)?.[1] || (tag === 'select' ? 'select-one' : '');
  const element = new Element(tag, id, type);
  element.value = attrs.match(/\bvalue="([^"]+)"/)?.[1] || '';
  elements.set(id, element);
}
const document = { getElementById: id => { if (!elements.has(id)) throw new Error('Missing DOM id: ' + id); return elements.get(id); }, querySelectorAll: () => [], querySelector: () => null, createElement: tag => new Element(tag), createDocumentFragment: () => new Element('#fragment'), addEventListener() {}, hidden: false };
const context = vm.createContext({ document, window: {addEventListener() {}}, location: {search: ''}, Option: class {constructor(text, value) { this.text = text; this.value = value; }}, URL, URLSearchParams, createStudio: () => ({sync() {}}), createDigestWorkspace: () => ({updateAvailability() {},setContext() {}}), createDigestDemo: () => ({}), console, setTimeout, clearTimeout });
context.createExplore = () => ({sync() {}});
const source = fs.readFileSync(path.join(sourceRoot, 'app.js'), 'utf8').replace(/^import[^\n]*\n/gm, '').replace(/\binitialize\(\);\s*$/, '');
vm.runInContext(source, context);
vm.runInContext('applySettings(DEFAULTS); updateControls();', context);
assert.equal(elements.get('visual_frames_per_minute').value, '4');
assert.equal(elements.get('visual_max_frames').value, '24');
assert.equal(elements.get('visual_auto_enabled').checked, true);
assert.equal(elements.get('visual_source').value, 'video');
assert.equal(elements.get('visual_frame_width').value, '1920');
assert.match(elements.get('visual-quality-hint').textContent, /FFmpeg/);
assert.equal(elements.get('native_video_fps').value, '1');
assert.match(elements.get('visual-sampling-hint').textContent, /600 秒概览预计 24 帧.*上限/);
assert.equal(elements.get('visual-priority').disabled, true);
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
vm.runInContext('dirty=false; renderStatus({settings:{...DEFAULTS}});', context);
assert.equal(elements.get('visual_layout').value, 'frames');
assert.equal(elements.get('native-video-test-button').disabled, true);
context.qualityFrames = [{timestamp:30,source:'video',width:1920,height:1080,image_url:context.testFrames[0].image_url}];
vm.runInContext('renderVisualResult({frames:qualityFrames,packing:{layout:"sheet",image_count:1,frame_count:4,input_bytes:10240,original_bytes:40960},usage:{prompt_tokens:400,total_tokens:450}})', context);
assert.match(elements.get('visual-result-note').textContent, /1 张图（覆盖 4 帧）.*10 KiB.*40 KiB.*400/);
vm.runInContext('renderNativeVideoResult({description:"合成片段",start_seconds:30,end_seconds:42,audio:true,model:"gemini/exact",byte_size:2048,usage:{prompt_tokens:630,total_tokens:670}})', context);
assert.match(elements.get('native-video-result-note').textContent, /30.00–42.00 秒.*含声音.*gemini\/exact.*630.*670/);
assert.equal(elements.get('native-video-result').hidden, false);
const checks = ['new defaults 4/min and 24/call','old saved cap4 retained','missing density defaults4','dirty status refresh preserves edits','collect saves density12 cap64','64 returned frames rendered','sampling limit note visible','cap65 rejected','units and labels','auto visual defaults on','saved off restored and explained','dirty refresh preserves auto switch','collect saves auto on/off','quality defaults video1920','saved economy and1280 restored','dirty refresh preserves source','actual source and dimensions displayed','download original model image','unsafe image sources rejected','failed task displays real stage and safe upstream code','legacy generic failed stage not duplicated','legacy visual layout and opt-in native defaults','sheet counts and measured input shown','native time, audio, model and usage shown'];
for (const id of ['chat_search','multi_share','agent_tools','native_video_auto','native_video_highlight','memory_enabled','interest_enabled','impression_enabled']) {
  assert.equal(elements.get(id).checked,false);
  elements.get(id).checked = true;
}
assert.equal(elements.get('ack_name').value,'逆夏夏');
assert.equal(elements.get('visual_sampling').value,'uniform');
checks.push('old settings preserve uniform sampling, name and opt-in defaults');
elements.get('visual_sampling').value = 'scene';
elements.get('ack_messages').value = '{name}收到\n等会儿聊';
elements.get('chat_guidance').value = '先说结论';
assert.equal(elements.get('memory_days').value,'90');
elements.get('embedding_provider_id').value = 'embed';
elements.get('rerank_provider_id').value = 'rerank';
elements.get('memory_days').value = '120';
assert.equal(elements.get('impression_daily_limit').value,'8');
elements.get('impression_daily_limit').value = '15';
elements.get('interest_seeds').value = '芯片、天文，芯片';
const saved = vm.runInContext('collectSettings()', context);
assert(saved.interest_enabled && saved.impression_enabled && saved.impression_daily_limit===15);
assert.equal(saved.interest_seeds,'芯片\n天文');
checks.push('independent interests and impressions are opt-in with bounded daily usage');
assert(saved.memory_enabled && saved.embedding_provider_id === 'embed' && saved.rerank_provider_id === 'rerank' && saved.memory_days===120);
checks.push('memory is opt-in and saves retention and both retrieval providers');
assert(saved.agent_tools && saved.native_video_auto && saved.native_video_highlight && saved.multi_share && saved.chat_search);
assert.equal(saved.visual_sampling,'scene');
assert.equal(saved.ack_messages, '{name}收到\n等会儿聊');
assert.equal(saved.chat_guidance,'先说结论');
checks.push('new interaction, AI tools, scene and native settings are submitted');
context.mixed = Array.from({length:28}, (_,i) => ({
  id:String(i), title:'任务'+i, status:i<16?'completed':i===27?'running':'queued'
}));
vm.runInContext('renderStatus({tasks:mixed})',context);
assert.equal(elements.get('task-list').children.length,22);
assert.equal(elements.get('tasks-more').hidden,false);
assert.equal(elements.get('task-list').children[11].children[1].textContent,'任务27');
checks.push('12 active jobs visible before ten history items');
elements.get('tasks-more').handlers.click();
assert.equal(elements.get('task-list').children.length,28);
assert.equal(elements.get('tasks-more').hidden,true);
checks.push('expand remaining history');
const el = id => elements.get(id);
const run = code => vm.runInContext(code, context);
const edit = (id, value) => {
  const target = el(id);
  target.value = value;
  for (const type of ['input','change']) el('settings-form').handlers[type]({type,target});
};
run('dirty=false; renderStatus({settings:{...DEFAULTS,visual_enabled:false,visual_auto_enabled:false,visual_mode:"describe",vision_provider_id:"vision-x",native_video_provider_id:"native-x",native_video_audio:true,visual_source:"storyboard"}})');
assert.equal(el('visual-fields').hidden,true);
for (const [value, count] of [['30',2],['1:00',4],['180',12],['10：00',24]]) {
  edit('visual-duration',value);
  assert.equal(el('visual-current-count').textContent,count+' 帧');
  assert.equal(el('visual-default-count').textContent,count+' 帧');
}
for (const value of ['0','-2','1:90','1:60:01','x','']) {
  edit('visual-duration',value);
  assert.equal(el('visual-comparison').hidden,true);
  assert.match(el('visual-sampling-hint').textContent,/有效时长/);
}
assert.equal(run('dirty'),false);
assert(!Object.hasOwn(run('collectSettings()'),'visual-duration'));
checks.push('seconds and time codes update estimates without editing settings or blocking save');
edit('visual-duration','10:00');
el('visual-priority').handlers.click();
const priority = run('collectSettings()');
assert(priority.visual_enabled && priority.visual_auto_enabled);
assert.equal(el('visual-fields').hidden,false);
assert.equal(el('visual_frames_per_minute').max,'60');
assert.equal(el('visual_max_frames').max,'240');
assert.equal(priority.visual_sampling,'adaptive');
assert.equal(priority.visual_source,'video');
assert.equal(priority.visual_layout,'sheet');
assert.equal(priority.visual_frames_per_minute,12);
assert.equal(priority.visual_max_frames,180);
assert.equal(priority.visual_frame_width,1280);
assert.equal(priority.native_video_fps,2);
assert.equal(priority.visual_mode,'describe');
assert.equal(priority.vision_provider_id,'vision-x');
assert.equal(priority.native_video_provider_id,'native-x');
assert(priority.native_video_audio && !priority.native_video_auto && !priority.native_video_highlight);
assert.equal(run('lastStatus.settings.visual_enabled'),false);
assert.equal(el('visual-test-button').disabled,true);
assert.equal(el('save-settings').disabled,false);
assert.equal(el('visual-current-count').textContent,'120 帧');
assert.equal(el('visual-default-bar').style.width,'20%');
assert.match(el('visual-scope-hint').textContent,/30 秒.*每秒 1 帧.*上限/);
edit('visual-duration','0:20:00');
assert.match(el('visual-sampling-hint').textContent,/预计 180 帧.*需 240 帧.*上限.*每分钟约 9 帧/);
checks.push('visual priority compares current with defaults, preserves model and native opt-ins, and waits for save');
el('native_video_highlight').checked = true;
run('updateControls()');
assert.equal(el('native-highlight-hint').hidden,false);
assert.match(el('native-highlight-hint').textContent,/还需开启聊天时自动分析动作片段/);
el('native_video_auto').checked = true;
el('visual-priority').handlers.click();
assert(run('collectSettings().native_video_highlight && collectSettings().native_video_auto'));
assert.match(el('native-highlight-hint').textContent,/条件已满足/);
edit('visual_source','storyboard');
assert.match(el('native-highlight-hint').textContent,/联看暂不生效.*视频解码/);
edit('visual_source','video');
edit('native_video_provider_id','');
assert.match(el('native-highlight-hint').textContent,/选择 Gemini 原生模型/);
checks.push('long-video highlight upload remains opt-in and lists missing requirements');
for (const [id,max] of [['visual_frames_per_minute',60],['visual_max_frames',240],['native_video_fps',4]]) {
  for (const bad of ['',0,-1,1.5,max+1]) {
    edit(id,bad);
    assert.throws(()=>run('collectSettings()'),new RegExp('1–'+max));
  }
  edit(id,max);
  assert.equal(run('collectSettings()')[id],max);
}
run('renderStatus({settings:{...DEFAULTS}})');
assert.equal(el('visual_max_frames').value,'240');
for (const mode of ['scene','uniform']) {
  run('applySettings({...DEFAULTS,visual_sampling:"adaptive",visual_frames_per_minute:60,visual_max_frames:240});updateControls()');
  edit('visual_sampling',mode);
  assert.equal(el('visual_frames_per_minute').max,'12');
  assert.equal(el('visual_max_frames').max,'64');
  assert.equal(run('collectSettings().visual_frames_per_minute'),12);
  assert.equal(run('collectSettings().visual_max_frames'),64);
  assert.equal(el('visual-limits-note').hidden,false);
  assert.match(el('visual-limits-note').textContent,/12 帧.*64 帧/);
  edit('visual_frames_per_minute',13);
  assert.throws(()=>run('collectSettings()'),/1–12/);
}
checks.push('adaptive and native integer limits enforced, switching back narrows limits and explains changes');
context.manyFrames = Array.from({length:241},(_,i)=>({...context.testFrames[0],timestamp:i}));
run('renderVisualResult({frames:manyFrames,sampling:{actual_mode:"adaptive",segment_count:8,refined_count:10,saved_count:6,compressed_count:128,payload_limited:true}})');
assert.equal(el('visual-frame-list').children.length,240);
assert.match(el('visual-result-note').textContent,/分段精读.*240 帧.*8 段.*10 帧.*6 帧.*128 帧.*大小限制/);
run('renderVisualResult({frames:manyFrames,sampling:{requested_mode:"adaptive",actual_mode:"uniform",fallback_reason:"故事板使用均匀采样"}})');
assert.equal(el('visual-frame-list').children.length,240);
assert.match(el('visual-result-note').textContent,/均匀采样.*故事板/);
run('renderVisualResult({frames:manyFrames,sampling:{actual_mode:"scene"}})');
assert.equal(el('visual-frame-list').children.length,64);
checks.push('adaptive results, fallback, compression and 240-frame preview preserve legacy cap');

async function checkVisualDemo(get) {
  const submit = () => get('settings-form').handlers.submit({preventDefault(){}});
  const watch = async question => {
    get('visual-question').value = question;
    await get('visual-test-form').handlers.submit({preventDefault(){}});
    assert.equal(get('visual-result').hidden,false,get('feedback-text').textContent);
    return get('visual-frame-list').children.length;
  };
  get('video-url').value = 'BV1xx411c7mD';
  get('visual-priority').handlers.click();
  get('native_video_provider_id').value = 'gemini-vision-demo';
  await submit();
  assert.equal(get('save-settings').disabled,true);
  assert.equal(get('visual-preset-note').hidden,true);
  assert.equal(await watch('看画面'),120);
  assert.match(get('visual-result-note').textContent,/分段精读.*变化处加采.*压缩[\s\S]*拼成 30 张图/);
  assert.equal(await watch('看 00:30–00:42 的画面'),12);
  assert.match(get('visual-result-note').textContent,/短区间目标 1 帧\/秒/);
  await get('native-video-test-button').handlers.click();
  assert.match(get('native-video-result-note').textContent,/30.00–42.00 秒.*2 帧\/秒/);
  assert.equal(await watch('第10到40秒的画面'),30);
  await get('native-video-test-button').handlers.click();
  assert.equal(get('native-video-result').hidden,true);
  assert.match(get('feedback-text').textContent,/最多 15 秒/);
  assert.equal(await watch('第10到41秒的画面'),7);
  assert.equal(await watch('第 30 秒看清文字'),1);
  assert.match(get('visual-result-note').textContent,/指定时刻采样/);
  assert.equal(await watch('00:30附近的画面'),3);
  get('visual_max_frames').value = '4';
  await submit();
  assert.equal(await watch('看 30秒-00:42 的画面'),4);
  assert.match(get('visual-result-note').textContent,/已达到单次总上限/);
}
async function checkSourceDemo() {
  context.createDigestDemo = () => ({post() {},get() {}});
  context.studioDemo = context.exploreDemo = () => () => undefined;
  run('dirty=false; bridge=createDemoBridge();renderStatus({settings:{...DEFAULTS}})');
  await checkVisualDemo(el);
  checks.push('saved demo simulates adaptive, short focus, timestamps, caps and native video FPS');
}
async function checkPreview(filename) {
  const page = fs.readFileSync(filename === '-' ? 0 : filename,'utf8');
  assert(page.includes("connect-src 'none'"));
  assert(!page.includes('AstrBotPluginView'));
  assert(!page.match(/<(script|link)\b[^>]+(?:src|href)=/i));
  const scripts = [...page.matchAll(/<script type="module">([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length,1);
  const nodes = new Map();
  for (const [,tag,attrs,id] of page.matchAll(/<([a-z][a-z0-9-]*)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
    const el = new Element(tag,id,attrs.match(/\btype="([^"]+)"/)?.[1]);
    el.value = attrs.match(/\bvalue="([^"]+)"/)?.[1] || '';
    el['aria-controls'] = attrs.match(/\baria-controls="([^"]+)"/)?.[1];
    el.getAttribute = name => el[name];
    el.querySelector = () => new Element('button');
    nodes.set(id,el);
  }
  const get = id => {assert(nodes.has(id),id);return nodes.get(id);};
  const listeners = {};
  const doc = {...document, getElementById:id=>nodes.get(id) ?? null, querySelector:()=>new Element(),
    addEventListener(name,fn) { (listeners[name] ??= []).push(fn); },
    dispatchEvent(evt) {for(const fn of listeners[evt.type]||[]) fn(evt);},
  };
  let week;
  get('subscription-time').closest = () => ({before(el){week=el;}});
  get('usage-days').value = '7';
  get('usage-view').value = 'videos';
  Element.prototype.createTHead = Element.prototype.createTBody = function() {
    const group = new Element();
    this.append(group);
    return group;
  };
  vm.runInNewContext(scripts[0][1], {
    document:doc, window:{addEventListener(){}}, Option:context.Option, URL,
    CustomEvent:class { constructor(type,{detail}) {Object.assign(this,{type,detail});} },
    setTimeout(){return 1;},clearTimeout(){},
  },{filename});
  const tick = () => new Promise(resolve=>setImmediate(resolve));
  await tick();
  assert.equal(get('connection').textContent,'演示数据',get('feedback-text').textContent);
  assert.match(get('version').textContent,/演示/);
  assert.equal(get('task-list').children.length,3);
  get('library-tab').handlers.click();
  await tick();
  assert.equal(get('lib-list').children.length,3);
  assert.match(get('lib-title').textContent,/芯片/);
  get('explore-tab').handlers.click();
  await tick();
  assert.equal(get('explore-workspace').hidden,false);
  assert(get('explore-workspace').children.length>0);
  get('usage-tab').handlers.click();
  await tick();
  assert.equal(get('usage-cards').children.length,4);
  assert.equal(get('usage-table').children.length,1);
  get('digests-tab').handlers.click();
  await tick();
  assert.equal(get('digest-workspace').hidden,false);
  assert(week);
  const [,shortcuts,days] = week.children;
  shortcuts.children.find(x=>x.textContent==='周一至周五').handlers.click();
  assert.deepEqual(days.children.map(x=>x.children[0].checked), [true,true,true,true,true,false,false]);
  get('reader-tab').handlers.click();
  assert.equal(get('reader-workspace').hidden,false);
  await checkVisualDemo(get);
  checks.push('bundled preview saves visual priority and simulates both video tests');
  checks.push('standalone HTML boots offline and switches five tabs', 'weekday preset selects Monday to Friday');
}

const done = checkSourceDemo().then(()=> process.argv[2] ? checkPreview(process.argv[2]) : undefined);
done.then(()=>console.log(JSON.stringify({checks,passed:checks.length,realBrowser:false})))
  .catch(err=>{console.error(err);process.exitCode = 1;});
