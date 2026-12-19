// Offline contract for the dashboard. Inputs and confirmations drive the real handlers.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag, text="", className="") {
    Object.assign(this, {tag, className, textContent:text, value:"", type:"", id:"",
      disabled:false, checked:false, hidden:false, children:[]});
  }
  get content() { return [this.textContent, ...this.children.map(item=>item.content)].join(" "); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children=items; }
  setAttribute(key,value) { this[key]=value; }
  focus() { this.focused=true; }
  showModal() { this.open=true; }
  close(value) { this.open=false; this.returnValue=value; this.onclose(); }
  all() { return this.children.flatMap(item=>[item,...item.all()]); }
  querySelectorAll(selector) { return this.all().filter(item=>item.tag===selector); }
  click() {
    assert.equal(this.disabled,false,this.id+" should be enabled");
    assert.equal(this.hidden,false,this.id+" should be visible");
    return this.onclick();
  }
}
const root=new Element("section");
const listeners={};
let readers=0,scrolls=0;
const document={
  getElementById(id) {
    if(id==="explore-workspace") return root;
    if(id==="reader-tab") return {click(){readers++;}};
    if(["memory-settings","journal-settings"].includes(id)) return {scrollIntoView(){scrolls++;}};
    assert.fail("Missing id "+id);
  },
  addEventListener(name,fn) { listeners[name]=fn; },
};
const source=fs.readFileSync(path.join(__dirname,"../views/settings/explore.js"),"utf8");
const timers=new Map();
let serial=0;
const context={document, setTimeout(fn,time){timers.set(++serial,{fn,time}); return serial;},
  clearTimeout(id) { timers.delete(id); }};
vm.runInNewContext(source.replace(/^export function /gm,"function "),context);
const get=id=>{
  const item=root.all().find(item=>item.id===id);
  assert.ok(item,"Missing "+id);
  return item;
};
const click=id=>get(id).click();
const submit=id=>get(id).onsubmit({preventDefault(){}});
const tab=detail=>listeners["bili-tab"]({detail});
const feed=(id,value)=>{
  const target=get("feed-"+id);
  assert.equal(target.disabled,false,target.id);
  if(target.type==="checkbox") target.checked=value;
  else target.value=value;
  get("feed-editor").oninput({target});
};
const query=value=>{get("memory-query").value=value; get("memory-query").oninput();};
const changeScope=value=>{get("memory-scope").value=value; return get("memory-scope").onchange();};
const journalScope=value=>{get("journal-scope").value=value; return get("journal-scope").onchange();};
const journalAction=text=>{
  const target=get("journal-items").querySelectorAll("button").find(item=>item.textContent===text);
  assert.ok(target,"Missing action "+text);
  return target;
};
const answer=choice=>{
  assert.equal(get("explore-confirm").open,true);
  return click(choice?"explore-yes":"explore-no");
};
const group="qq:GroupMessage:101", second="qq:GroupMessage:102";
const state={settings:{enabled:true,group_ids:["101","102"],memory_enabled:false,memory_days:90,
  embedding_provider_id:"",rerank_provider_id:""},
sessions:[{label:"示例群",umo:group},{label:"另一个群",umo:second},
  {label:"未启用的群",umo:"qq:GroupMessage:103"},{label:"私聊",umo:"qq:FriendMessage:101"}]};
let connected=false;
const demo=context.exploreDemo(state);
let backend=demo;
const requests=[],feedback=[];
const ui=context.createExplore({
  textNode:(...args)=>new Element(...args),formatTime:ts=>"T"+ts,
  safeHttpUrl:value=>value, isUsable:()=>connected, status:()=>state,
  errorText:error=>error.message, showFeedback:msg=>feedback.push(msg),
  refreshStatus:async()=>{},
  apiPost:async(route,data)=>{requests.push({route,...data}); return backend(route,data);},
});

async function tests() {
  await tab("explore");
  assert.equal(requests.length,0);
  assert.equal(get("feed-save").disabled,true);
  connected=true;
  ui.sync();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.length,1);
  assert.equal(requests.at(-1).action,"state");
  assert.equal(get("feed-target").children.length,3);
  assert.equal(get("feed-enabled").checked,false);
  assert.equal(get("feed-publish").disabled,true);
  assert.equal(get("feed-learn").checked,false);
  assert.match(get("feed-profiles").content,/光刻/);
  const removeProfile=get("feed-profiles").querySelectorAll("button")[0].click();
  answer(true);
  await removeProfile;
  assert.equal(requests.at(-1).action,"clear_profile");
  assert.equal(requests.at(-1).target,group);
  assert.doesNotMatch(get("feed-profiles").content,/光刻/);

  await click("feed-new");
  assert.equal(get("feed-learn").disabled,true);
  feed("name","新的追踪");
  feed("value","123");
  feed("title-filter","芯片制造");
  feed("interests","物理，科技\n物理、工程");
  feed("interval-minutes","5");
  await submit("feed-editor");
  assert.match(get("feed-notice").content,/整数/);
  feed("interval-minutes","120");
  feed("target",group);
  feed("learn",true);
  feed("enabled",true);
  feed("publish",true);
  feed("target",second);
  assert.equal(get("feed-publish").checked,false);
  assert.equal(get("feed-learn").checked,false);
  feed("publish",true);
  const cancel=submit("feed-editor");
  assert.match(get("explore-confirm-message").content,/另一个群/);
  answer(false);
  await cancel;
  assert.equal(requests.filter(x=>x.action==="save").length,0);
  await tab("reader");
  await tab("explore");
  await click("explore-refresh");
  assert.equal(get("feed-name").value,"新的追踪");
  assert.equal(get("feed-value").value,"123");
  assert.equal(get("feed-publish").checked,true);
  assert.equal(get("feed-run").disabled,true);
  const save=submit("feed-editor");
  answer(true);
  await save;
  const plan=requests.at(-1).plan;
  assert.equal(plan.source,"up");
  assert.equal(plan.title_filter,"芯片制造");
  assert.match(get("feed-list").content,/系列 · 芯片制造/);
  assert.equal("id" in plan,false);
  assert.equal(plan.publish,true);
  assert.deepEqual(Array.from(plan.interests),["物理","科技","工程"]);
  assert.equal(timers.size,1);
  await click("feed-run");
  assert.equal(requests.at(-1).action,"run");
  assert.match(get("feed-history").content,/预览.*芯片/);
  const id=requests.at(-1).id;
  backend=(route,data)=>{
    const result=demo(route,data);
    result.plans.find(p=>p.id===id).running=true;
    result.busy=true;
    result.runs.push({name:"起点",status:"empty",stage:"已记录起点，后续只读新投稿"});
    return result;
  };
  await ui.refresh();
  assert.match(get("feed-history").content,/已记录起点/);
  assert.equal(get("feed-run").hidden,true);
  assert.equal(get("feed-delete").disabled,true);
  assert.equal([...timers.values()][0].time,4500);
  backend=demo;
  await click("feed-cancel");
  assert.equal(requests.at(-1).id,id);
  assert.equal(requests.at(-1).action,"cancel");
  state.settings.group_ids=["101"];
  ui.sync();
  assert.equal(get("feed-run").disabled,true);
  assert.equal(get("feed-publish").disabled,true);
  feed("enabled",false);
  assert.equal(get("feed-save").disabled,false);
  assert.equal(get("feed-publish").checked,false);
  state.settings.group_ids.push("102");
  ui.sync();
  feed("name","未保存");
  const discard=click("feed-new");
  answer(false);
  await discard;
  assert.equal(get("feed-name").value,"未保存");
  const remove=click("feed-delete");
  answer(true);
  await remove;
  assert.equal(requests.at(-1).action,"delete");
  assert.equal(requests.at(-1).id,id);
  assert.doesNotMatch(get("feed-list").content,/新的追踪/);

  // Multi-part previews preserve the checkpoint, use the requested part and skip interest ranking.
  const course=get("feed-list").children.find(item=>item.content.includes("注意力机制实验课"));
  await course.click();
  assert.match(get("feed-progress").content,/上次读完 P1.*下一集 P2/);
  await click("feed-run");
  assert.match(get("feed-history").querySelectorAll("a")[0].href,/\?p=2$/);
  assert.match(get("feed-progress").content,/下一集 P2/);
  feed("enabled",true);
  await submit("feed-editor");
  assert.match(get("feed-progress").content,/下一集 P2/);
  feed("enabled",false);
  await submit("feed-editor");
  assert.match(get("feed-progress").content,/下一集 P2/);
  backend=(route,data)=>{
    const result=demo(route,data);
    result.plans.find(p=>p.id==="course").next_page=0;
    return result;
  };
  await ui.refresh();
  assert.match(get("feed-progress").content,/已追平/);
  backend=demo;
  await click("feed-new");
  feed("name","跟读");
  feed("target",group);
  feed("learn",true);
  feed("interests","兴趣一");
  feed("title-filter","旧系列");
  feed("source","parts");
  assert.equal(get("feed-learn").disabled,true);
  feed("value","https://www.bilibili.com/video/BV1xx411c7mD/?p=3&share=1");
  assert.equal(Number(get("feed-start-page").value),3);
  feed("start-page","0");
  await submit("feed-editor");
  assert.match(get("feed-notice").content,/起始 P/);
  feed("start-page","4");
  await submit("feed-editor");
  const series=requests.at(-1).plan;
  assert.equal(series.source,"parts");
  assert.equal(series.start_page,4);
  assert.equal(series.title_filter,"");
  assert.equal(series.learn,false);
  assert.equal(series.interests.length,0);
  assert.equal(get("feed-value").value,"BV1xx411c7mD");
  assert.match(get("feed-progress").content,/从 P4 开始/);
  await click("feed-run");
  assert.match(get("feed-history").querySelectorAll("a")[0].href,/\?p=4$/);
  assert.match(get("feed-progress").content,/等待检查/);

  await click("explore-memory");
  assert.equal(timers.size,0);
  assert.equal(get("memory-query").disabled,true);
  assert.equal(get("memory-import").disabled,true);
  assert.equal(get("memory-erase-all").disabled,false);
  click("memory-configure");
  assert.equal(readers,1);
  assert.equal(scrolls,1);

  // Existing impressions remain readable and removable while new writes are disabled.
  await click("explore-journal");
  assert.equal(get("explore-notes").hidden,false);
  assert.equal(get("explore-journal")["aria-pressed"],"true");
  assert.equal(get("journal-interests").hidden,true);
  assert.equal(journalAction("写感想").disabled,true);
  assert.equal(journalAction("删除感想").disabled,false);
  assert.match(get("journal-items").content,/晶圆/);
  assert.match(get("journal-items").querySelectorAll("a")[0].href,/BV1xx411c7mD\?p=1$/);
  click("journal-configure");
  assert.equal(readers,2);
  assert.equal(scrolls,2);
  state.settings.memory_enabled=true;
  state.settings.interest_enabled=true;
  state.settings.interest_seeds="数学\n光刻";
  state.settings.impression_daily_limit=2;
  await ui.refresh();
  assert.equal(get("journal-interests").hidden,false);
  assert.match(get("journal-interests").content,/光刻.*起始兴趣.*1 条视频/);
  assert.ok(get("journal-interests").querySelectorAll("meter")[0].value>0);
  assert.match(get("journal-status").content,/自动生成已关闭/);
  click("journal-configure");
  assert.equal(readers,3);
  assert.equal(scrolls,3);
  assert.equal(journalAction("写感想").disabled,false);
  const postpone=journalAction("写感想").click();
  assert.match(get("explore-confirm-message").content,/聊天模型.*费用/);
  answer(false);
  await postpone;
  assert.equal(requests.filter(item=>item.action==="write").length,0);
  const write=journalAction("写感想").click();
  answer(true);
  await write;
  assert.equal(requests.at(-2).route,"journal");
  assert.equal(requests.at(-2).action,"write");
  assert.equal(requests.at(-2).key,"BV1xx411c7mE:1");
  assert.equal(requests.at(-2).scope,"@library");
  assert.match(get("journal-budget").content,/1 \/ 2/);
  assert.match(get("journal-items").content,/例句/);
  assert.match(get("journal-interests").content,/语言模型/);
  const rewrite=journalAction("重写感想").click();
  assert.match(get("explore-confirm-message").content,/替换旧感想/);
  answer(true);
  await rewrite;
  assert.equal(journalAction("重写感想").disabled,true);
  assert.match(get("journal-status").content,/额度已用完/);
  const erase=get("journal-items").children.find(item=>item.content.includes("例句"))
    .querySelectorAll("button").find(item=>item.textContent==="删除感想").click();
  assert.match(get("explore-confirm-message").content,/保留原视频记忆/);
  answer(true);
  await erase;
  assert.equal(requests.at(-2).action,"erase");
  assert.equal(requests.at(-2).key,"BV1xx411c7mE:1");
  assert.doesNotMatch(get("journal-items").content,/例句/);
  assert.match(get("journal-items").content,/注意力机制/);
  assert.doesNotMatch(get("journal-interests").content,/语言模型/);
  state.settings.impression_daily_limit=8;
  await journalScope(group);
  assert.equal(requests.at(-1).scope,group);
  assert.doesNotMatch(get("journal-items").content,/芯片/);
  assert.match(get("journal-items").content,/海风/);
  assert.match(get("journal-interests").content,/灯塔/);
  const fromTopic=get("journal-interests").querySelectorAll("button").find(item=>item.textContent==="灯塔");
  const beforePrefill=requests.length;
  await fromTopic.click();
  assert.equal(get("explore-archive").hidden,false);
  assert.equal(get("memory-scope").value,group);
  assert.equal(get("memory-query").value,"灯塔");
  assert.deepEqual(requests.slice(beforePrefill).map(item=>item.action),["state"]);
  await click("explore-journal");
  assert.equal(get("journal-scope").value,group);
  await journalScope("@library");
  backend=(route,data)=>{
    const result=demo(route,{...data,page:1});
    result.page_size=1;
    result.page=data.page;
    result.items=result.items.slice(data.page-1,data.page);
    result.busy=data.page===1;
    result.can_write=data.page===1;
    result.warning="演示提醒";
    result.items[0].impression="<img src=x onerror=alert(1)>";
    result.items[0].topics=["<script>bad()</script>"];
    result.items[0].url="javascript:bad()";
    return result;
  };
  await ui.refresh();
  assert.equal([...timers.values()][0].time,4000);
  assert.match(get("journal-notice").content,/正在生成/);
  assert.equal(journalAction("重写感想").disabled,true);
  assert.equal(get("journal-items").querySelectorAll("script").length,0);
  assert.equal(get("journal-items").querySelectorAll("img").length,0);
  assert.match(get("journal-items").content,/onerror/);
  assert.match(get("journal-items").querySelectorAll("a")[0].href,/^https:\/\/www\.bilibili\.com/);
  await click("journal-next");
  assert.equal(requests.at(-1).page,2);
  assert.equal(get("journal-next").disabled,true);
  assert.match(get("journal-status").content,/此会话未启用/);
  assert.match(get("journal-warning").content,/演示提醒/);
  assert.equal(journalAction("重写感想").disabled,true);
  assert.equal(timers.size,0);
  await click("journal-prev");
  assert.equal(get("journal-prev").disabled,true);
  backend=demo;
  await click("explore-memory");
  await changeScope("@library");
  ui.sync();
  query("晶圆");
  await submit("memory-form");
  assert.match(get("memory-results").content,/光刻.*晶圆/);
  assert.match(get("memory-results").content,/00:18 – 00:32/);
  assert.match(get("memory-results").querySelectorAll("a")[0].href,/video\/BV1xx411c7mD\?p=1&t=18$/);
  assert.match(get("memory-result-info").content,/关键词/);
  assert.equal(get("memory-reindex").disabled,true);
  state.settings.embedding_provider_id="embed";
  state.settings.rerank_provider_id="rank";
  ui.sync();
  const rebuild=click("memory-reindex");
  answer(true);
  await rebuild;
  assert.equal(requests.at(-2).action,"reindex");
  assert.equal(requests.at(-2).scope,"@library");
  query("晶圆注意力");
  await submit("memory-form");
  assert.match(get("memory-result-info").content,/向量.*关键词.*已使用模型重排序/);
  assert.equal(get("memory-results").children.length,2);
  await changeScope(group);
  assert.equal(get("memory-query").value,"");
  assert.equal(get("memory-results").children.length,0);
  assert.equal(get("memory-import").hidden,true);
  assert.doesNotMatch(get("memory-videos").content,/芯片/);
  assert.match(get("memory-videos").content,/海风/);
  await tab("reader");
  await tab("explore");
  assert.equal(get("memory-scope").value,group);
  assert.equal(get("memory-import").hidden,true);
  // The journal request may already be in flight when an administrator forgets a video.
  await click("explore-journal");
  await journalScope(group);
  const snapshot=demo("journal",{action:"state",scope:group});
  let finishJournal;
  backend=(route,data)=>route==="journal"?
    new Promise(resolve=>{finishJournal=resolve;}):demo(route,data);
  const pendingJournal=ui.refresh();
  await click("explore-memory");
  const forget=get("memory-videos").querySelectorAll("button")[0].click();
  assert.match(get("explore-confirm-message").content,/记忆和感想/);
  answer(true);
  await forget;
  finishJournal(snapshot);
  await pendingJournal;
  assert.doesNotMatch(get("journal-items").content,/海风|灯塔/);
  backend=demo;
  assert.equal(requests.at(-2).action,"forget");
  assert.equal(requests.at(-2).scope,group);
  assert.ok(requests.at(-2).key);
  assert.doesNotMatch(get("memory-videos").content,/海风/);
  await changeScope("@library");
  const ingest=click("memory-import");
  answer(true);
  await ingest;
  assert.equal(requests.at(-2).action,"import");
  assert.equal(get("memory-videos").children.length,3);
  backend=(route,data)=>{
    if(data.action==="query") return {
      items:[{...demo("memory",{action:"state",scope:"@library"}).listing.items[0],
        url:"javascript:bad()",text:"<img src=x onerror=bad()>"}],
      mode:"lexical",warning:"向量模型不可用，已改用关键词。",reranked:false};
    const result=demo(route,data);
    result.listing.page_size=2;
    result.listing.page=data.page;
    result.listing.items=result.listing.items.slice((data.page-1)*2,data.page*2);
    return result;
  };
  await ui.refresh();
  await click("memory-next");
  assert.equal(requests.at(-1).page,2);
  assert.equal(get("memory-next").disabled,true);
  await click("memory-prev");
  query("模型");
  await submit("memory-form");
  assert.match(get("memory-notice").content,/向量模型不可用/);
  assert.match(get("memory-results").content,/onerror/);
  assert.equal(get("memory-results").querySelectorAll("img").length,0);
  assert.match(get("memory-results").querySelectorAll("a")[0].href,/^https:\/\/www.bilibili.com\//);
  backend=demo;
  const wipe=click("memory-erase-all");
  answer(false);
  await wipe;
  assert.equal(requests.filter(item=>item.scope==="*").length,0);
  const scoped=click("memory-erase");
  answer(true);
  await scoped;
  assert.equal(requests.at(-2).scope,"@library");
  assert.equal(requests.at(-2).key,undefined);
  const reimport=click("memory-import");
  answer(true);
  await reimport;
  const all=click("memory-erase-all");
  answer(true);
  await all;
  assert.equal(requests.at(-2).scope,"*");
  assert.equal(get("memory-erase-all").disabled,true);
  await click("explore-journal");
  assert.doesNotMatch(get("journal-items").content,/芯片|晶圆|灯塔|注意力机制/);
  assert.match(get("journal-items").content,/还没有视频/);
  await click("explore-memory");

  // Late responses and confirmations cannot reveal or mutate a previous account's data.
  let release;
  backend=()=>new Promise(resolve=>{release=resolve;});
  query("旧账号");
  const pending=submit("memory-form");
  ui.forget();
  release({mode:"lexical",items:[{text:"已清除资料"}]});
  await pending;
  assert.doesNotMatch(root.content,/已清除资料/);
  assert.equal(get("memory-query").value,"");
  backend=demo;
  await ui.refresh();
  const testImport=click("memory-import");
  answer(true);
  await testImport;
  await click("explore-journal");
  const staleWrite=journalAction("写感想").click();
  const beforeChange=requests.length;
  ui.forget();
  await staleWrite;
  assert.equal(requests.length,beforeChange);
  assert.equal(get("journal-items").children.length,0);
  backend=()=>new Promise(resolve=>{release=resolve;});
  const staleJournal=ui.refresh();
  ui.forget();
  release(demo("journal",{action:"state",scope:"@library"}));
  await staleJournal;
  assert.equal(get("journal-items").children.length,0);
  backend=demo;
  await click("explore-feeds");
  const staleDelete=click("feed-delete");
  const previous=requests.length;
  ui.forget();
  await staleDelete;
  assert.equal(requests.length,previous);
  assert.equal(get("feed-list").children.length,0);
  backend=()=>{throw new Error("连接已断开");};
  await ui.refresh();
  assert.equal(feedback.at(-1),"连接已断开");
  assert.equal(get("feed-save").disabled,true);
  await tab("library");
  assert.equal(timers.size,0);
  console.log("Series tracking, interest links, impressions, scoped recall, quotas and account changes passed.");
}
tests().catch(err=>{ console.error(err);process.exitCode=1; });
