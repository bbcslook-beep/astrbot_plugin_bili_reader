// Scoped views share navigation and account change invalidation.
const library = "@library";
const sources = {up:"UP 主追踪",parts:"分 P 追更",hot:"综合热门",weekly:"每周必看",search:"关键词搜索"};
const defaults = {name:"",source:"up",value:"",target:"",interests:[],learn:false,
  start_page:1,title_filter:"",enabled:false,publish:false,interval_minutes:360,daily_limit:3,max_video_minutes:30};
const runLabels = {running:"正在浏览",done:"已完成",empty:"没有新内容",failed:"未完成",
  cancelled:"已取消",uncertain:"请核对送达情况"};

function partsProgress(plan) {
  if(!plan.total_pages) return "从 P"+(plan.start_page || 1)+" 开始 · 等待检查";
  if(plan.next_page>plan.total_pages) return "等待 P"+plan.next_page+" 更新 · 当前 "+plan.total_pages+" P";
  const read=plan.last_page?"上次读完 P"+plan.last_page+" · ":"";
  return read+(plan.next_page?"下一集 P"+plan.next_page:"已追平，等待更新")+" · 共 "+plan.total_pages+" P";
}

function stamp(seconds) {
  const value = Math.max(0,Math.floor(seconds || 0));
  const parts = [Math.floor(value/60)%60,value%60];
  if (value>=3600) parts.unshift(Math.floor(value/3600));
  return parts.map(n=>String(n).padStart(2,"0")).join(":");
}

export function createExplore({apiPost,textNode:node,showFeedback,errorText,formatTime,isUsable,
                               status,refreshStatus,safeHttpUrl}) {
  const root = document.getElementById("explore-workspace");
  const make = (tag,id,text="",css="") => {
    const item = node(tag,text,css);
    if(id) item.id = id;
    return item;
  };
  const wrap = (css,...items) => {
    const item = node("div","",css);
    item.append(...items);
    return item;
  };
  const button = (id,title,css="text-link") => {
    const item = make("button",id,title,css);
    item.type="button";
    return item;
  };
  const hint = text=>node("p",text,"field-hint");
  const heading = (tag,title,...actions)=>wrap("panel-heading",
    wrap("explore-title",node("span",tag,"section-number"),node("h2",title)),...actions);
  const option = (value,label)=>{
    const item = node("option",label);
    item.value = value;
    return item;
  };
  const field = (caption,input,...extras)=>{
    const label=node("label",caption);
    label.htmlFor=input.id;
    return wrap("field",label,input,...extras);
  };
  const videoLink = (video,label,time)=>{
    // Build an explicit Bilibili permalink; never insert remote markup or redirects.
    const bv = video.bvid || "";
    const part = Number.isInteger(video.page) && video.page>0 ? video.page : 1;
    const href = /^BV[a-zA-Z0-9]{10}$/.test(bv) ? safeHttpUrl(
      "https://www.bilibili.com/video/"+bv+"?p="+part+
      (Number.isFinite(time)?"&t="+Math.max(0,Math.floor(time)):"")) : "";
    const el = node(href?"a":"strong",label,"explore-link");
    if(href) { el.href=href; el.target="_blank"; el.rel="noopener noreferrer"; }
    return el;
  };
  const sessionLabel = scope=>{
    if(scope===library) return "管理员资料库";
    const isolated=/^[^:\s]+:GroupMessage:([0-9]+)_([0-9]+)$/.exec(scope);
    if(isolated) return "群 "+isolated[2]+" · 成员 "+isolated[1];
    return (status()?.sessions || []).find(s=>s.umo===scope)?.label || scope;
  };
  const settings = ()=>status()?.settings || {};
  const usable = ()=>isUsable() && !!status()?.settings;
  const confirmBox=make("dialog","explore-confirm");
  const confirmTitle=make("h3","explore-confirm-title");
  const message=make("p","explore-confirm-message","","field-hint");
  confirmBox.setAttribute("aria-labelledby",confirmTitle.id);
  confirmBox.setAttribute("aria-describedby",message.id);
  const cancel=button("explore-no","取消","button secondary");
  cancel.autofocus=true;
  const accept=button("explore-yes","确认","button primary");
  confirmBox.append(confirmTitle,message,wrap("studio-actions",cancel,accept));
  cancel.onclick=()=>confirmBox.close("no");
  accept.onclick=()=>confirmBox.close("yes");
  function confirmAction(title,detail) {
    confirmTitle.textContent=title;
    message.textContent=detail;
    confirmBox.returnValue="no";
    return new Promise(resolve=>{
      confirmBox.onclose=()=>resolve(confirmBox.returnValue==="yes");
      confirmBox.showModal();
    });
  }
  const feedButton=button("explore-feeds","自主浏览","button secondary");
  const memoryButton=button("explore-memory","长期记忆","button secondary");
  const journalButton=button("explore-journal","兴趣与感想","button secondary");
  const reload=button("explore-refresh","刷新");
  const toolbar=wrap("studio-line explore-nav",wrap("studio-tools",feedButton,memoryButton,journalButton),reload);
  const feedView=make("div","explore-plans","","explore-stack");
  const memoryView=make("div","explore-archive","","explore-stack");
  const journalView=make("div","explore-notes","","explore-layout");
  feedButton.setAttribute("aria-controls",feedView.id);
  memoryButton.setAttribute("aria-controls",memoryView.id);
  journalButton.setAttribute("aria-controls",journalView.id);
  root.replaceChildren(toolbar,feedView,memoryView,journalView,confirmBox);

  let active=false,mode="feeds",generation=0,timer,awaitingStatus=false;
  const pending = new Map();
  const busy = route=>pending.has(route);
  const announce=(el,text,error=false)=>{
    el.textContent=text;
    el.className="field-hint"+(error?" explore-error":"");
  };
  async function perform(route,task) {
    if(!usable() || busy(route)) return;
    const id=Symbol(route);
    pending.set(route,id);
    const current=()=>pending.get(route)===id;
    sync();
    try {
      await task(current);
    } catch(err) {
      if(current()) {
        const reason=errorText(err);
        announce(pages[route].notice,reason,true);
        if(active && mode===route) showFeedback(reason,true);
      }
    } finally {
      if(current()) {
        pending.delete(route);
        sync();
        if(mode===route) schedule();
      }
    }
  }
  function configureMemory(section="memory-settings") {
    document.getElementById("reader-tab").click();
    document.getElementById(section).scrollIntoView({block:"center"});
  }
  function prepareSearch(scope,term) {
    if(!active || !usable() || busy("memory")) return;
    mode="memory";
    pages.memory.prepare(scope,term);
    return refresh();
  }
  function invalidateJournal() {
    // Memory deletion cascades to impressions. A previous in-flight state
    // response must never restore a deleted entry in the other view.
    pending.delete("journal");
    pages.journal.reset();
    if(active && mode==="journal") refresh();
  }
  const helpers={node,make,wrap,button,hint,heading,option,field,videoLink,sessionLabel,
    settings,usable,status,formatTime,apiPost,confirmAction,announce,perform,busy,
    configureMemory,prepareSearch,invalidateJournal};
  const pages={feeds:feedsUI(feedView,helpers),memory:memoryUI(memoryView,helpers),
    journal:journalUI(journalView,helpers)};
  function schedule() {
    clearTimeout(timer);
    if(!active || document.hidden || !usable() || busy(mode)) return;
    const delay=pages[mode].pollDelay();
    if(delay) timer=setTimeout(refresh,delay);
  }
  function sync() {
    reload.disabled=!usable() || busy(mode);
    reload.textContent=busy(mode)?"处理中…":"刷新";
    feedButton.setAttribute("aria-pressed",String(mode==="feeds"));
    memoryButton.setAttribute("aria-pressed",String(mode==="memory"));
    journalButton.setAttribute("aria-pressed",String(mode==="journal"));
    feedView.hidden=mode!=="feeds";
    memoryView.hidden=mode!=="memory";
    journalView.hidden=mode!=="journal";
    for(const page of Object.values(pages)) page.sync();
    // A tab can be opened while the first host status request is still in flight.
    if(awaitingStatus && active && usable() && !document.hidden) {
      awaitingStatus=false;
      Promise.resolve().then(refresh);
    }
  }
  function refresh() {
    clearTimeout(timer);
    awaitingStatus=active && !usable();
    sync();
    if(active && usable() && !document.hidden) return pages[mode].load();
  }
  function forget() {
    generation++;
    awaitingStatus=active && !usable();
    pending.clear();
    clearTimeout(timer);
    if(confirmBox.open) confirmBox.close("no");
    for(const page of Object.values(pages)) page.reset();
    sync();
  }
  feedButton.onclick=()=>{mode="feeds"; return refresh();};
  memoryButton.onclick=()=>{mode="memory"; return refresh();};
  journalButton.onclick=()=>{
    if(mode!=="journal" && !busy("journal")) pages.journal.clear();
    mode="journal";
    return refresh();
  };
  reload.onclick=async()=>{
    const id=generation;
    await refreshStatus();
    if(generation===id) await refresh();
  };
  document.addEventListener("bili-tab",event=>{
    active=event.detail==="explore";
    return refresh();
  });
  document.addEventListener("visibilitychange",()=>{if(active) refresh();});
  forget();
  return {sync,refresh,forget};
}

function feedsUI(view,ui) {
  const {node,make,wrap,button,hint,heading,option,field,videoLink,sessionLabel,settings,
    usable,status,formatTime,apiPost,confirmAction,announce,perform,busy}=ui;
  const plans=make("div","feed-list");
  const create=button("feed-new","＋ 新建");
  const catalog=wrap("panel",heading("FOLLOWING","我的计划",create),plans);
  const profiles=make("div","feed-profiles");
  const profilePanel=wrap("panel",heading("INTERESTS","群兴趣"),
    hint("开启学习的计划只统计该群分享视频的标题等信息，兴趣词最多保留 30 天。"),profiles);
  const title=heading("DISCOVERY","新建浏览计划");
  const form=make("form","feed-editor","","panel");
  form.noValidate=true;
  const controls={};
  function input(key,tag="input") {
    const el=make(tag,"feed-"+key.replaceAll("_","-"));
    controls[key]=el;
    return el;
  }
  const name=input("name");
  name.maxLength=50;
  name.placeholder="例如，周末科学观察";
  const source=input("source","select");
  for(const [key,label] of Object.entries(sources)) source.append(option(key,label));
  const value=input("value");
  const location=field("UP 主",value);
  const titleFilter=input("title_filter");
  titleFilter.maxLength=80;
  titleFilter.placeholder="例如，深空观测日志";
  const matchTitle=field("系列标题关键词 · 可选",titleFilter,
    hint("只追标题中含此词的新投稿，按发布时间从早到晚读。留空追踪全部新投稿。"));
  const start=number("start_page","从第几 P 开始",1,9999);
  const progress=make("p","feed-progress","","inline-note");
  const target=input("target","select");
  const interests=input("interests","textarea");
  interests.rows=2;
  interests.maxLength=320;
  interests.placeholder="例如，天文、望远镜、观测技巧";
  const preference=field("优先推荐的兴趣词 · 可选",interests,
    hint("逗号、顿号或换行分隔，最多 10 个，每个不超过 24 字。"));
  function number(key,caption,min,max) {
    const item=input(key);
    Object.assign(item,{type:"number",min,max,step:1});
    return field(caption,item);
  }
  function toggle(key,label,detail) {
    const item=input(key);
    item.type="checkbox";
    const description=node("span","");
    description.append(node("strong",label),node("small",detail));
    const track=node("span","","switch");
    track.append(item,node("span","","switch-track"));
    const row=node("label","","toggle-row");
    row.append(description,track);
    return row;
  }
  const learn=toggle("learn","按群兴趣推荐","开始定时浏览后，从该群分享的视频学习兴趣，不读取普通聊天内容。");
  const enabled=toggle("enabled","定时浏览","每轮只读一集，使用字幕或已有转写，整理推荐可能产生模型用量。");
  const publish=toggle("publish","自动发到所选群","仅定时运行时发送。关闭后仍可在这里查看阅读结果。");
  const scopeHint=hint("");
  const sourceHint=hint("");
  const clockHint=hint("");
  const editorState=make("span","feed-state","","badge neutral");
  title.append(editorState);
  const save=button("feed-save","保存计划","button primary");
  save.type="submit";
  const run=button("feed-run","预览一次","button secondary");
  const stop=button("feed-cancel","取消本轮","button secondary");
  const remove=button("feed-delete","删除计划","text-link danger-text");
  const notice=make("p","feed-notice","","field-hint");
  notice.setAttribute("role","status");
  form.append(title,wrap("explore-pair",field("计划名称",name),field("视频来源",source)),
    location,matchTitle,start,sourceHint,progress,field("推荐范围",target,scopeHint),preference,
    wrap("explore-numbers",number("interval_minutes","间隔（分钟）",30,1440),
      number("daily_limit","每日上限（条）",1,10),number("max_video_minutes","片长上限（分钟）",1,120)),
    hint("间隔 30 至 1440 分钟，每天最多 10 条，单条最长 120 分钟。北京时间零点重置。"),
    enabled,learn,publish,clockHint,
    wrap("studio-line",remove,wrap("studio-actions",stop,run,save)),
    hint("保存后可预览。预览只更新资料库，不发群消息、不推进追踪进度，也不写长期记忆。实际尝试阅读会占用今日额度。"),
    notice);
  const history=make("div","feed-history");
  view.append(wrap("explore-layout",wrap("explore-stack",catalog,profilePanel),form),
    wrap("panel",heading("ACTIVITY","最近浏览"),history));
  let state, selected, dirty=false, targetsKey="", allowed=new Set(), writing=false;

  function syncTargets(current=target.value) {
    const groups=(status()?.sessions || []).filter(s=>{
      const group=/^[^:\s]+:GroupMessage:([0-9]{1,20})$/.exec(s.umo);
      return group && s.umo.length<=250 && (settings().group_ids || []).includes(group[1]);
    });
    const key=JSON.stringify([current,groups]);
    if(key===targetsKey) return;
    targetsKey=key;
    allowed=new Set(groups.map(s=>s.umo));
    target.replaceChildren(option("","仅存入管理员资料库"));
    for(const group of groups) target.append(option(group.umo,(group.label || group.umo)+" · "+group.umo.split(":")[0]));
    if(current && !allowed.has(current)) target.append(option(current,"已不可用 · "+current));
    target.value=current;
  }
  function sourceFields() {
    const up=source.value==="up",parts=source.value==="parts";
    location.hidden=!up && !parts && source.value!=="search";
    matchTitle.hidden=!up;
    start.hidden=!parts;
    learn.hidden=preference.hidden=parts;
    location.children[0].textContent=up?"UP 主 UID 或空间链接":parts?"多分 P 视频链接或 BV 号":"搜索关键词";
    value.maxLength=up || parts?2048:80;
    value.placeholder=up?"数字 UID 或 https://space.bilibili.com/…":
      parts?"例如，https://www.bilibili.com/video/BV1xx411c7mD?p=3":"单个关键词，例如深空探测";
    sourceHint.textContent=up?"首次定时检查只记录起点，之后阅读新投稿的第 1 P。更改系列关键词会重设起点。":
      parts?"按分 P 顺序阅读，追平后继续检查更新。暂停后可续读。更换视频、起始 P 或推荐范围会重设进度。":
      "按兴趣排序，每轮选一条未读视频，读取第 1 P。";
  }
  function edit(plan,edited=false) {
    selected=plan?.id || "";
    dirty=edited;
    const item={...defaults,...plan};
    syncTargets(item.target);
    for(const [key,control] of Object.entries(controls)) {
      if(control.type==="checkbox") control.checked=!!item[key];
      else control.value=key==="interests"?item.interests.join("、"):item[key];
    }
    title.children[0].children[1].textContent=selected?"编辑浏览计划":"新建浏览计划";
    sourceFields();
    announce(notice,"");
  }
  const selectedPlan=()=>state?.plans.find(p=>p.id===selected);
  function sync() {
    syncTargets();
    const pending=!usable() || !state || busy("feeds");
    const off=!usable() || !state || writing;
    const valid=allowed.has(target.value);
    const invalid=!!target.value && !valid;
    const current=selectedPlan();
    const running=!!current?.running;
    progress.hidden=source.value!=="parts" || current?.source!=="parts";
    progress.textContent=progress.hidden?"":(dirty?"已保存的进度 · ":"")+partsProgress(current);
    scopeHint.textContent=invalid?"该群已不可用。请先暂停计划或改选已启用的群。":
      valid?"启用长期记忆后，该群能回查定时读到的视频。发送推荐还需单独开启自动发群。":
      "可选范围为已接触且在启用列表中的群。不选群时，阅读结果仅供管理员使用。";
    editorState.textContent=dirty?"未保存":running?"正在浏览":current?.enabled?"定时运行":"未启用";
    clockHint.textContent=!settings().enabled?"插件已停用。":current ?
      "今日已用 "+current.today+" / "+current.daily_limit+
      (current.enabled && current.next_at?" · 下次检查 "+formatTime(current.next_at):"") : "默认只在你主动预览时读取。";
    for(const el of Object.values(controls)) el.disabled=off;
    controls.learn.disabled=off || !valid || learn.hidden;
    controls.publish.disabled=off || !valid || !controls.enabled.checked;
    save.disabled=pending || !dirty || running || (invalid && controls.enabled.checked);
    run.disabled=pending || !current || dirty || invalid || !settings().enabled ||
      state.busy || current.today>=current.daily_limit;
    stop.hidden=!running;
    stop.disabled=pending || !running;
    remove.hidden=!current;
    remove.disabled=pending || !current || running;
    run.hidden=running;
    create.disabled=pending || state.plans.length>=20;
    for(const el of plans.querySelectorAll("button")) el.disabled=pending;
    for(const el of profiles.querySelectorAll("button")) el.disabled=pending;
  }
  function choose(plan) {
    return perform("feeds",async current=>{
      if(dirty && !await confirmAction("放弃未保存的更改？","切换计划后，当前编辑的内容会丢失。")) return;
      if(!current()) return;
      edit(plan);
      renderCatalog();
      name.focus();
    });
  }
  function renderCatalog() {
    plans.replaceChildren();
    if(!state.plans.length) plans.append(hint("还没有计划。先选一位 UP 主，或从热门视频开始探索。"));
    for(const item of state.plans) {
      const entry=button("","","lib-entry");
      entry.append(node("small",sources[item.source]+" · "+(item.running?"浏览中":item.enabled?"已启用":"已暂停")),
        node("strong",item.name),node("span",sessionLabel(item.target || library)+" · "+
          (item.enabled && item.publish?"自动发群":"不发群消息")));
      if(item.source==="parts") entry.append(node("span",partsProgress(item),"series-progress"));
      if(item.source==="up" && item.title_filter) entry.append(node("span","系列 · "+item.title_filter));
      entry.setAttribute("aria-pressed",String(item.id===selected));
      entry.onclick=()=>choose(item);
      plans.append(entry);
    }
  }
  function renderHistory() {
    history.replaceChildren();
    if(!state.runs.length) history.append(hint("保存计划后点击“预览一次”，在这里查看视频、推荐理由和阅读结果。"));
    for(const item of state.runs) {
      const label=item.preview?"预览":item.sent?"已发送":"定时";
      const status=runLabels[item.status] || item.status;
      const block=wrap("explore-record",wrap("studio-line",node("strong",item.name),
        node("small",[formatTime(item.started_at),label,status].join(" · "))));
      if(item.title) block.append(videoLink(item,item.title),
        hint([item.author,item.bvid,item.page?"P"+item.page:"",item.part_title].filter(Boolean).join(" · ")));
      if(item.reason) block.append(hint("推荐依据 · "+item.reason));
      if(item.summary) block.append(node("p",item.summary,"studio-text"));
      if(["running","empty"].includes(item.status) && item.stage) block.append(hint(item.stage));
      if(item.error) block.append(node("p",item.error,"field-hint explore-error"));
      if(item.status==="uncertain" && !item.error) block.append(hint("发送结果不确定，请先到群内核对。系统不会自动重发。"));
      history.append(block);
    }
    profiles.replaceChildren();
    if(!state.profiles.length) profiles.append(hint("还没有已学习的兴趣词。"));
    for(const profile of state.profiles) {
      const clear=button("","清除","text-link danger-text");
      clear.setAttribute("aria-label","清除 "+sessionLabel(profile.target)+" 的兴趣");
      clear.onclick=()=>request("clear_profile",{target:profile.target},
        ["清除该群兴趣？",sessionLabel(profile.target)+" 的已学兴趣将清除，当前浏览任务会停止。手动兴趣词仍保留。"]);
      const tags=wrap("explore-tags");
      for(const term of profile.terms) tags.append(node("span",term.word+" · "+term.count));
      profiles.append(wrap("explore-record",wrap("studio-line",node("strong",sessionLabel(profile.target)),clear),tags));
    }
  }
  function readPlan() {
    const item={...defaults,name:name.value.trim(),source:source.value,target:target.value,
      value:location.hidden?"":value.value.trim(),
      title_filter:matchTitle.hidden?"":titleFilter.value.trim(),
      interests:preference.hidden?[]:[...new Set(interests.value.split(/[,，、\n]/).map(x=>x.trim()).filter(Boolean))]};
    if(selected) item.id=selected;
    if(!item.name || item.name.length>50) throw new Error("请填写 1 至 50 字的计划名称。");
    if(!location.hidden && !item.value) throw new Error("请填写"+location.children[0].textContent+"。");
    if(item.title_filter.length>80) throw new Error("系列标题关键词不能超过 80 字。");
    if(item.source==="parts") {
      item.start_page=Number(controls.start_page.value);
      if(!Number.isInteger(item.start_page) || item.start_page<1 || item.start_page>9999)
        throw new Error("起始 P 需要填写 1 到 9999 之间的整数。");
    }
    if(item.interests.length>10 || item.interests.some(x=>x.length>24)) throw new Error("最多 10 个兴趣词，每个不超过 24 字。");
    for(const key of ["interval_minutes","daily_limit","max_video_minutes"]) {
      const control=controls[key];
      item[key]=Number(control.value);
      if(!Number.isInteger(item[key]) || item[key]<Number(control.min) || item[key]>Number(control.max))
        throw new Error("请按表单提示填写范围内的整数。");
    }
    item.enabled=controls.enabled.checked;
    item.learn=!learn.hidden && !!item.target && controls.learn.checked;
    item.publish=item.enabled && !!item.target && controls.publish.checked;
    return item;
  }
  function request(action,data={},prompt) {
    return perform("feeds",async current=>{
      if(prompt && !await confirmAction(...prompt)) return;
      if(!current()) return;
      const old=state;
      writing=action!=="state";
      sync();
      if(writing) announce(notice,"正在处理…");
      try {
        const next=await apiPost("feeds",{action,...data});
        if(!current()) return;
        state=next;
        if(action==="save") {
          edit(selectedPlan() || state.plans.find(p=>!old.plans.some(prev=>prev.id===p.id)));
          announce(notice,"计划已保存。"+(data.plan.publish?"定时运行会向所选群发送推荐。":"未开启自动发群。"));
        } else if(action==="delete") {
          edit(state.plans[0]);
          announce(notice,"已删除计划。");
        } else {
          if(!dirty && (!old || selected)) edit(!old ? state.plans[0] : selectedPlan());
          if(action==="run") announce(notice,"已启动预览，请查看最近浏览。不会发群消息。");
          if(action==="cancel") announce(notice,"已请求取消本轮。");
          if(action==="clear_profile") announce(notice,"已清除群兴趣。");
        }
        renderCatalog();
        renderHistory();
      } finally { if(current()) writing=false; }
    });
  }
  function changed(event) {
    const el=event.target;
    if(el===source) {
      value.value=titleFilter.value="";
      controls.start_page.value=1;
      sourceFields();
    }
    if(el===value && source.value==="parts") {
      const part=/[?&]p=([0-9]+)(?:[&#]|$)/.exec(value.value.trim());
      if(part) controls.start_page.value=Number(part[1]);
    }
    if(el===target) { controls.publish.checked=false; controls.learn.checked=false; }
    if(el===controls.enabled && !el.checked) controls.publish.checked=false;
    dirty=true;
    announce(notice,"");
    sync();
  }
  form.oninput=changed;
  form.onchange=changed;
  create.onclick=()=>choose();
  form.onsubmit=event=>{
    event.preventDefault();
    if(save.disabled) return;
    try {
      const plan=readPlan();
      const prompt=plan.publish?["确认定时发群？","将按计划向 "+sessionLabel(plan.target)+
        " 发送视频推荐，每天最多 "+plan.daily_limit+" 条。预览不会发送。"]:null;
      return request("save",{plan},prompt);
    } catch(err) { announce(notice,err.message,true); }
  };
  remove.onclick=()=>request("delete",{id:selected},["删除浏览计划？","将停止并删除“"+selectedPlan().name+"”的浏览计划。"]);
  run.onclick=()=>request("run",{id:selected});
  stop.onclick=()=>request("cancel",{id:selected});
  return {
    notice,sync,load:()=>request("state"),
    pollDelay:()=>state?.busy?4500:state?.plans.some(p=>p.enabled) && settings().enabled?30000:0,
    reset() {
      state=undefined;
      writing=false;
      targetsKey="";
      for(const list of [plans,profiles,history]) list.replaceChildren();
      edit();
    }
  };
}

function memoryUI(view,ui) {
  const {node,make,wrap,button,hint,heading,option,field,videoLink,sessionLabel,settings,
    usable,formatTime,apiPost,confirmAction,announce,perform,busy}=ui;
  const configure=button("memory-configure","配置模型 →");
  configure.onclick=()=>ui.configureMemory();
  const overview=make("p","memory-overview","","field-hint");
  const warning=make("p","memory-warning","","field-hint explore-error");
  const cards=make("div","memory-cards","","health-grid");
  const scope=make("select","memory-scope");
  const query=make("input","memory-query");
  query.type="search";
  query.maxLength=200;
  query.placeholder="例如，光刻技术怎样把图案转移到晶圆上？";
  const search=button("memory-search","检索记忆","button primary");
  search.type="submit";
  const form=make("form","memory-form");
  form.append(field("记忆范围",scope),field("检索问题",query),search);
  const notice=make("p","memory-notice","","field-hint");
  notice.setAttribute("role","status");
  const results=make("div","memory-results");
  const resultInfo=make("p","memory-result-info","","field-hint");
  const resultBox=wrap("panel",heading("MATCHES","相关片段"),resultInfo,results);
  const ingest=button("memory-import","导入资料库","button secondary");
  const reindex=button("memory-reindex","补建向量","button secondary");
  const guide=hint("");
  const inventory=make("div","memory-videos");
  const prev=button("memory-prev","上一页");
  const next=button("memory-next","下一页");
  const position=make("span","memory-page");
  const erase=button("memory-erase","清空当前范围","text-link danger-text");
  const eraseAll=button("memory-erase-all","清空所有记忆","text-link danger-text");
  const footer=wrap("studio-line",wrap("studio-actions",prev,position,next),wrap("studio-actions",erase,eraseAll));
  const catalog=wrap("panel",heading("INDEX","记忆管理",wrap("studio-actions",ingest,reindex)),
    guide,inventory,footer);
  view.append(wrap("panel",heading("LONG-TERM MEMORY","跨视频检索",configure),
    overview,warning,cards,form,
    hint("每次仅查一个范围，最多返回 5 个片段。群聊可发送“B站回忆 关键词”回查该群记忆。"),
    notice),resultBox,catalog);

  let activeScope=library, page=1, data;
  function clearResults() {
    results.replaceChildren();
    resultInfo.textContent="";
    resultBox.hidden=true;
  }
  function reset() {
    activeScope=library;
    page=1;
    data=undefined;
    scope.replaceChildren(option(library,sessionLabel(library)));
    scope.value=library;
    query.value="";
    for(const el of [inventory,cards]) el.replaceChildren();
    position.textContent=warning.textContent="";
    announce(notice,"");
    clearResults();
  }
  function sync() {
    const st=settings();
    const base=usable() && !busy("memory");
    const ready=base && !!data;
    const enabled=!!(st.enabled && st.memory_enabled);
    const canIndex=enabled && ready;
    const mode=!st.embedding_provider_id?"关键词检索":"向量与关键词混合检索";
    overview.textContent=enabled?"记忆保留 "+st.memory_days+" 天 · "+mode+
      (st.rerank_provider_id?" · 已选择重排序模型":" · 未启用模型重排序")+
      "。所选服务可能接收查询和视频文字。":"长期记忆未启用。可查看或删除已有记录，在“视频阅读 → 长期记忆”中开启检索。";
    scope.disabled=!base;
    query.disabled=!canIndex;
    search.disabled=!canIndex || !query.value.trim();
    ingest.hidden=activeScope!==library;
    ingest.disabled=ingest.hidden || !canIndex;
    reindex.disabled=!canIndex || !st.embedding_provider_id || !data?.listing.total;
    guide.textContent=(ingest.hidden?"":"导入会从本地资料库选取最近最多 5 条视频，只加入管理员范围。")+
      "每次可为最多 5 条待处理视频补建向量。使用向量模型可能产生用量。";
    prev.disabled=!ready || page<=1;
    next.disabled=!ready || page*data.listing.page_size>=data.listing.total;
    erase.disabled=!ready || !data?.listing.total;
    eraseAll.disabled=!ready || !data?.stats.videos;
    for(const el of inventory.querySelectorAll("button")) el.disabled=!ready;
  }
  function renderState() {
    const {stats,listing}=data;
    if(!listing.total) clearResults();
    const entries=new Map(stats.scopes.map(s=>[s.scope,s]));
    const known=[...new Set([library,...entries.keys(),activeScope])];
    scope.replaceChildren(...known.map(id=>option(id,sessionLabel(id)+(id===library?"":" · "+id.split(":")[0]))));
    scope.value=activeScope;
    const row=entries.get(activeScope) || {videos:0,chunks:0,embedded:0};
    cards.replaceChildren();
    for(const [caption,count] of [["视频",row.videos],["文字片段",row.chunks],["已向量化片段",row.embedded]]) {
      cards.append(wrap("",node("span",caption),node("strong",String(count))));
    }
    warning.textContent=[stats.pending?"后台索引中 · "+stats.pending+" 条":"",stats.warning].filter(Boolean).join(" · ");
    inventory.replaceChildren();
    if(!listing.items.length) inventory.append(hint("这个范围还没有视频记忆。"));
    for(const item of listing.items) {
      const del=button("","忘记","text-link danger-text");
      del.setAttribute("aria-label","忘记 "+item.title+" P"+item.page);
      del.onclick=()=>mutate("forget",{scope:activeScope,key:item.key},[
        "忘记这条视频？","将删除“"+sessionLabel(activeScope)+"”中《"+item.title+"》P"+item.page+" 的记忆和感想，保留其他范围及资料库中的原文。"]);
      const meta=[item.author,item.bvid,"P"+item.page,item.chunks+" 个片段",
        item.embedded+" 已向量化",formatTime(item.updated_at)].filter(Boolean).join(" · ");
      inventory.append(wrap("explore-video",wrap("",videoLink(item,item.title),hint(meta)),del));
    }
    position.textContent=page+" / "+Math.max(1,Math.ceil(listing.total/listing.page_size))+" 页 · "+listing.total+" 条";
  }
  async function loadState(current,requested=page) {
    const response=await apiPost("memory",{action:"state",scope:activeScope,page:requested});
    if(!current()) return;
    if(response.scope!==activeScope) throw new Error("记忆范围已变化，请刷新页面。");
    if(requested>1 && !response.listing.items.length) return loadState(current,1);
    data=response;
    page=response.listing.page;
    renderState();
  }
  const load=requested=>perform("memory",current=>loadState(current,requested));
  function prepare(nextScope,text="") {
    activeScope=nextScope;
    page=1;
    data=undefined;
    cards.replaceChildren();
    inventory.replaceChildren();
    position.textContent=warning.textContent="";
    query.value=text;
    if(scope.value!==activeScope) {
      scope.replaceChildren(option(activeScope,sessionLabel(activeScope)));
      scope.value=activeScope;
    }
    announce(notice,"");
    clearResults();
  }
  scope.onchange=()=>{
    prepare(scope.value);
    return load();
  };
  prev.onclick=()=>load(page-1);
  next.onclick=()=>load(page+1);
  query.oninput=()=>{clearResults(); announce(notice,""); sync();};
  form.onsubmit=event=>{
    event.preventDefault();
    if(search.disabled) return;
    const text=query.value.trim();
    if(text.length>200) return announce(notice,"问题最多 200 字。",true);
    return perform("memory",async current=>{
      clearResults();
      announce(notice,"正在匹配片段…");
      const response=await apiPost("memory",{action:"query",scope:activeScope,query:text});
      if(!current()) return;
      const labels={hybrid:"向量 + 关键词",lexical:"关键词",vector:"向量"};
      resultInfo.textContent=[sessionLabel(activeScope),labels[response.mode] || "检索",
        response.reranked?"已使用模型重排序":"未使用模型重排序",response.items.length+" 个片段"].join(" · ");
      announce(notice,response.warning || "",!!response.warning);
      if(!response.items.length) results.append(hint("没有匹配的片段。试试更具体的关键词，或选择其他范围。"));
      for(const item of response.items) {
        const meta=[item.author,item.bvid,"P"+item.page,item.source?.startsWith("subtitle")?"字幕":"语音转写"]
          .filter(Boolean).join(" · ");
        results.append(wrap("explore-record",wrap("studio-line",videoLink(item,item.title,item.start),
          node("strong",stamp(item.start)+" – "+stamp(item.end),"explore-time")),hint(meta),
          node("p",item.text,"studio-text")));
      }
      resultBox.hidden=false;
    });
  };
  function mutate(action,payload,prompt) {
    return perform("memory",async current=>{
      if(!await confirmAction(...prompt) || !current()) return;
      announce(notice,action==="forget"?"正在删除…":"正在建立索引…");
      const result=await apiPost("memory",{action,...payload});
      if(!current()) return;
      clearResults();
      if(action==="forget") {
        ui.invalidateJournal();
        query.value="";
        if(payload.scope==="*") { activeScope=library; page=1; }
        announce(notice,"已删除 "+result.deleted+" 条视频记忆。");
      } else {
        announce(notice,["本次处理 "+result.videos+" 条视频，"+result.chunks+" 个片段，"+
          result.embedded+" 个已向量化。",result.warning].filter(Boolean).join(" "),!!result.warning);
      }
      await loadState(current);
    });
  }
  ingest.onclick=()=>mutate("import",{scope:library},["导入管理员记忆？",
    "读取资料库最近最多 5 条完整视频文字。配置向量模型后，相应内容会提交给该模型。本次导入不会自动写感想。"]);
  reindex.onclick=()=>mutate("reindex",{scope:activeScope},["补建向量索引？",
    "将“"+sessionLabel(activeScope)+"”中最多 5 条待处理视频的文字提交给当前向量模型。"]);
  erase.onclick=()=>mutate("forget",{scope:activeScope},["清空当前范围？",
    "永久删除“"+sessionLabel(activeScope)+"”中的全部视频记忆和感想，其他范围不受影响。"]);
  eraseAll.onclick=()=>mutate("forget",{scope:"*"},["清空所有长期记忆？",
    "永久删除管理员、所有群及私聊的 "+data.stats.videos+" 条视频记忆和相关感想。此操作无法撤销。"]);
  return {notice,reset,sync,prepare,load:()=>load(),pollDelay:()=>data?.stats.pending?5000:0};
}

function journalUI(view,ui) {
  const {node,make,wrap,button,hint,heading,option,field,videoLink,sessionLabel,settings,
    usable,formatTime,apiPost,confirmAction,announce,perform,busy}=ui;
  const scope=make("select","journal-scope");
  const configure=button("journal-configure","设置 →");
  configure.onclick=()=>ui.configureMemory(settings().memory_enabled?"journal-settings":"memory-settings");
  const guide=make("p","journal-guide","","field-hint");
  const interests=make("div","journal-interests");
  const profile=wrap("panel journal-profile",heading("INTERESTS","独立兴趣",configure),
    field("记忆范围",scope),guide,interests);
  const budget=make("span","journal-budget","","subtle-tag");
  const activity=make("p","journal-status","","field-hint");
  const warning=make("p","journal-warning","","field-hint explore-error");
  const notice=make("p","journal-notice","","field-hint");
  notice.setAttribute("role","status");
  const notes=make("div","journal-items");
  const prev=button("journal-prev","上一页");
  const next=button("journal-next","下一页");
  const position=make("span","journal-page");
  const footer=wrap("studio-line journal-footer",wrap("studio-actions",prev,position,next));
  view.append(profile,wrap("panel journal-diary",heading("WATCH JOURNAL","观看感想",budget),
    activity,hint("聊天发送「B站感想」或「B站感想 关键词」，只查本会话已有的感想。"),warning,notice,notes,footer));
  let activeScope=library,page=1,data,actions=[];

  function clear() {
    data=undefined;
    actions=[];
    for(const el of [interests,notes]) el.replaceChildren();
    position.textContent=warning.textContent=budget.textContent="";
    announce(notice,"");
  }
  function reset() {
    activeScope=library;
    page=1;
    scope.replaceChildren(option(library,sessionLabel(library)));
    scope.value=library;
    clear();
  }
  function sync() {
    const st=settings();
    const enabled=st.enabled && st.memory_enabled;
    const ready=usable() && !busy("journal");
    const allowed=enabled && data?.can_write;
    const limited=data && data.today>=data.daily_limit;
    scope.disabled=!ready;
    prev.disabled=!ready || page<=1;
    next.disabled=!ready || !data || page*data.page_size>=data.total;
    footer.hidden=!data?.total;
    budget.hidden=!data;
    guide.textContent=!enabled?"请先在设置中启用插件和长期记忆。":
      !st.interest_enabled?"独立兴趣已关闭。在设置中开启后，机器人会按起始兴趣和这个范围的记忆挑选视频。":
      data && !allowed?"此会话已停用，暂停计算兴趣。":
      "起始兴趣在各范围通用，记忆分开计算。条形越长，选片时权重越高。点兴趣词可预填检索问题。";
    interests.hidden=!enabled || !st.interest_enabled;
    for(const item of interests.querySelectorAll("button")) item.disabled=!ready || !allowed || busy("memory");
    const label=!enabled?"长期记忆已停用，已有感想仍可查看或删除。":
      data && !allowed?"此会话未启用，已有感想仍可查看或删除。":
      limited?"今日额度已用完，北京时间零点重置。":
      st.impression_enabled?"视频阅读和定时浏览会自动写感想，与手动生成共用额度。":"自动生成已关闭，可以逐条选择视频写感想。";
    activity.textContent=label+" 感想是机器人对视频片段的个人看法，不会自动发群。";
    for(const {write,erase} of actions) {
      write.disabled=!ready || !allowed || limited || !!data?.busy || busy("memory");
      if(erase) erase.disabled=!ready || busy("memory");
    }
  }
  function drawProfile() {
    interests.replaceChildren();
    if(!data.interests.length && data.can_write)
      interests.append(hint("还没有兴趣词。添加起始兴趣，或让机器人先读几条视频。"));
    const max=Math.max(1,...data.interests.map(item=>item.score));
    for(const {term,score,count,seed} of data.interests) {
      const provenance=[seed?"起始兴趣":"",count?count+" 条视频":""].filter(Boolean).join(" · ");
      const meter=node("meter","");
      meter.max=max;
      meter.value=score;
      meter.setAttribute("aria-label",term+" 的兴趣权重");
      const prefill=button("",term,"text-link journal-keyword");
      prefill.setAttribute("aria-label","在长期记忆中预填 "+term);
      prefill.onclick=()=>ui.prepareSearch(activeScope,term);
      const line=wrap("studio-line",prefill,node("small",provenance));
      interests.append(wrap("journal-topic",line,meter));
    }
  }
  function drawDiary() {
    const scopes=new Set([library,...data.scopes.map(row=>row.scope),activeScope]);
    scope.replaceChildren(...Array.from(scopes,id=>option(id,sessionLabel(id)+
      (id===library?"":" · "+id.split(":")[0]))));
    scope.value=activeScope;
    budget.textContent="今日已用 "+data.today+" / "+data.daily_limit+" 次";
    warning.textContent=data.warning || "";
    if(data.busy) announce(notice,"正在生成感想，完成后会自动刷新。");
    notes.replaceChildren();
    actions=[];
    if(!data.items.length) notes.append(hint(activeScope===library?
      "还没有视频。可以在“长期记忆”中导入资料库，或在后台试读一条视频。":
      "这个范围还没有视频记忆。先在对应会话中分享一条有字幕的视频。"));
    for(const item of data.items) {
      const entry=node("article","","journal-entry");
      const part="P"+item.page+(item.part_title?" "+item.part_title:"");
      const source=item.source?.startsWith("subtitle")?"字幕":"语音转写";
      const meta=[item.author,item.bvid,part,source].filter(Boolean).join(" · ");
      entry.append(videoLink(item,item.title),hint(meta));
      if(item.impression) {
        entry.append(node("p",item.impression,"studio-text journal-impression"));
        if(item.topics?.length) entry.append(wrap("explore-tags",...item.topics.map(t=>node("span",t))));
      }
      const write=button("",item.impression?"重写感想":"写感想");
      const erase=item.impression?button("","删除感想","text-link danger-text"):null;
      const tools=wrap("studio-actions",write);
      const name="《"+item.title+"》P"+item.page;
      write.setAttribute("aria-label",write.textContent+" "+name);
      write.onclick=()=>mutate("write",item,write.textContent+"？",
        "将把“"+sessionLabel(activeScope)+"”中"+name+" 的视频片段提交给聊天模型，消耗 1 次额度，可能产生费用。"+
        (item.impression?"成功后会替换旧感想。":""));
      if(erase) {
        erase.setAttribute("aria-label","删除感想 "+name);
        erase.onclick=()=>mutate("erase",item,"删除这条感想？",
          "将删除“"+sessionLabel(activeScope)+"”中"+name+" 的感想和相关话题，保留原视频记忆。");
        tools.append(erase);
      }
      actions.push({write,erase});
      const stamp=item.impression?"写于 "+formatTime(item.written_at):"收录于 "+formatTime(item.updated_at);
      entry.append(wrap("studio-line",node("small",stamp),tools));
      notes.append(entry);
    }
    position.textContent=page+" / "+Math.max(1,Math.ceil(data.total/data.page_size))+" 页 · "+data.total+" 条视频";
  }
  async function loadState(current,requested=page) {
    const result=await apiPost("journal",{action:"state",scope:activeScope,page:requested});
    if(!current()) return;
    if(result.scope!==activeScope) throw new Error("记忆范围已变化，请刷新页面。");
    if(requested>1 && !result.items.length) return loadState(current,1);
    data=result;
    page=result.page;
    announce(notice,"");
    drawProfile();
    drawDiary();
  }
  function mutate(action,item,title,message) {
    return perform("journal",async current=>{
      if(!await confirmAction(title,message) || !current() || !usable()) return;
      const result=await apiPost("journal",{action,scope:activeScope,key:item.key});
      if(!current()) return;
      if(!result.ok) throw new Error("感想未更新，请刷新后重试。");
      // A newly written impression moves to the top of the first page.
      if(action==="write") page=1;
      else clear();
      await loadState(current);
      if(current() && action==="erase") announce(notice,"已删除感想，视频记忆仍保留。");
    });
  }
  const load=requested=>perform("journal",current=>loadState(current,requested));
  scope.onchange=()=>{
    activeScope=scope.value;
    page=1;
    clear();
    return load();
  };
  prev.onclick=()=>load(page-1);
  next.onclick=()=>load(page+1);
  return {notice,reset,sync,clear,load:()=>load(),pollDelay:()=>data?.busy?4000:0};
}

// All demo data lives in this page. No scheduler, platform or provider is started.
export function exploreDemo(state) {
  const now=()=>Math.floor(Date.now()/1000);
  const firstGroup=(state.sessions || []).find(s=>s.umo.includes(":GroupMessage:"))?.umo;
  const plans=[{...defaults,name:"周末科学观察",source:"weekly",id:"example",target:firstGroup || "",
    interests:["芯片","科学实验"],today:0,next_at:0,running:false},
    {...defaults,name:"注意力机制实验课",source:"parts",value:"BV1xx411c7mE",id:"course",
      today:1,last_page:1,next_page:2,total_pages:4,next_at:0,running:false}];
  let serial=0,profiles=firstGroup?[{target:firstGroup,terms:[{word:"实验",count:3},{word:"光刻",count:2}]}]:[];
  const runs=[];
  function feeds({action,plan,id,target}) {
    if(action==="save") {
      if(plan.source==="up" && !/^(?:https?:\/\/space\.bilibili\.com\/)?[1-9][0-9]{0,18}(?:\/.*)?$/.test(plan.value))
        throw new Error("请填写有效的数字 UID 或 UP 主空间链接。");
      const index=plans.findIndex(p=>p.id===plan.id);
      const saved={...plan,id:plan.id || "example"+(++serial),today:plans[index]?.today || 0,
        next_at:plan.enabled?now()+60*plan.interval_minutes:0,running:false};
      if(saved.source==="parts") {
        const matched=/^(?:(?:https?:\/\/)?(?:(?:www|m)\.)?bilibili\.com\/video\/)?(BV[a-zA-Z0-9]{10})\/?(?:[?#]\S*)?$/.exec(saved.value);
        if(!matched) throw new Error("请填写 BV 号或含 BV 号的 B 站视频链接。");
        saved.value=matched[1];
        const old=plans[index];
        const keep=old && ["source","value","target","start_page"].every(key=>old[key]===saved[key]);
        saved.last_page=keep?old.last_page:0;
        saved.next_page=keep?old.next_page:plan.start_page;
        saved.total_pages=keep?old.total_pages:0;
      }
      if(index<0) plans.unshift(saved);
      else plans[index]=saved;
    }
    if(action==="clear_profile") profiles=profiles.filter(p=>p.target!==target);
    const index=plans.findIndex(p=>p.id===id);
    if(action==="delete" && index>=0) plans.splice(index,1);
    if(action==="run" && index>=0) {
      const p=plans[index];
      p.today++;
      const sample=p.source==="parts"?
        {title:"注意力机制实验课 · 演示",bvid:p.value,page:p.next_page,author:"模型实验室",
          reason:"分 P 追更 · P"+p.next_page+" · 演示预览",
          summary:"对比两个例句中同一个词指代的对象，观察上下文如何影响注意力分配。"}:
        {title:p.title_filter? p.title_filter+" · 示例投稿":"一块芯片，是怎样制造出来的？",bvid:"BV1xx411c7mD",
          page:1,author:"微观制造",reason:"演示 · "+sources[p.source]+"，优先考虑 "+(p.interests.join("、") || "近期视频"),
          summary:"光刻把电路图案转移到晶圆表面，薄膜沉积与刻蚀决定结构的形状。"};
      runs.unshift({id:String(++serial),plan_id:id,name:p.name,preview:true,sent:false,status:"done",
        started_at:now(),finished_at:now(),...sample});
    }
    return {plans,runs:runs.slice(0,30),profiles,busy:false};
  }
  function video(index,scope) {
    const bvid="BV1xx411c7m"+["D","E","F"][index];
    const title=["一块芯片，是怎样制造出来的？","用一个小实验，理解注意力机制","海风、旧街与城市慢行"][index];
    const text=["光刻把电路图案转移到晶圆表面。","查询与键的相似度决定了注意力权重。","天黑以前，在海边的灯塔看日落。"][index];
    return {scope,key:bvid+":1",title,bvid,page:1,source:"subtitle",author:["微观制造","模型实验室","周末影像馆"][index],
      part_title:"",impression:"",topics:[],written_at:0,
      text,start:18+index*17,end:32+index*17,chunks:1,embedded:0,updated_at:now()};
  }
  let rows=[video(0,library),video(1,library)];
  if(firstGroup) rows.push(video(2,firstGroup));
  const samples={
    BV1xx411c7mD:["我最想弄懂的是，电路图案转移到晶圆上时，怎样保证每一层都能对齐？下次我想找一段专门讲套刻误差的实验。",["光刻","芯片制造"]],
    BV1xx411c7mE:["例句里的同一个词，换个上下文就会改变注意力分配。我想再试试，把句子中的代词换掉，看看其他词的权重怎么变。",["注意力机制","语言模型"]],
    BV1xx411c7mF:["我喜欢这段关于等日落的描述。为了等到灯塔亮起来，愿意在海边多待一会儿，听上去就是一次值得记住的旅行。",["城市漫步","灯塔"]]
  };
  function reflect(row) {
    const [impression,topics]=samples[row.bvid];
    Object.assign(row,{written_at:now(),impression,topics});
  }
  reflect(rows[0]);
  if(firstGroup) reflect(rows[2]);
  let today=0;
  function journal({action,scope,key,page=1}) {
    const records=rows.filter(row=>row.scope===scope);
    const daily_limit=state.settings.impression_daily_limit || 8;
    const can_write=!!(state.settings.enabled && state.settings.memory_enabled &&
      (scope===library || state.settings.group_ids.includes(scope.split(":")[2])));
    if(action==="write" || action==="erase") {
      const item=records.find(row=>row.key===key);
      if(!item) throw new Error("该范围的记忆已清除。");
      if(action==="erase") Object.assign(item,{written_at:0,impression:"",topics:[]});
      else {
        if(!can_write || today>=daily_limit) throw new Error("请检查记忆设置及今日额度。");
        today++;
        reflect(item);
      }
      return {ok:true};
    }
    const interests=[];
    if(can_write && state.settings.interest_enabled) {
      const seeds=(state.settings.interest_seeds || "").split(/[\r\n，,、]/).map(t=>t.trim()).filter(Boolean);
      for(const term of new Set([...seeds,...records.flatMap(item=>item.topics)])) {
        const seed=seeds.includes(term);
        const count=records.filter(row=>row.topics.includes(term) || row.title.includes(term)).length;
        interests.push({term,seed,count,score:Math.min(12,(seed?8:0)+3*count)});
      }
      interests.sort((a,b)=>b.score-a.score);
    }
    const scopes=memory({action:"state",scope}).stats.scopes;
    const items=records.sort((a,b)=>b.written_at-a.written_at).slice((page-1)*8,page*8);
    return {scope,scopes,interests,items,page,page_size:8,total:records.length,busy:false,
      warning:"",today,daily_limit,can_write};
  }
  function counts(items) {
    return {videos:items.length,chunks:items.length,embedded:items.filter(row=>row.embedded).length};
  }
  function memory({action,scope,key,query}) {
    const records=rows.filter(row=>row.scope===scope);
    if(action==="query") {
      const terms=[...new Set(query.toLowerCase().replace(/\s/g,""))];
      const items=records.map(row=>({...row,score:terms.filter(term=>
        (row.title+row.author+row.text).toLowerCase().includes(term)).length}))
        .filter(row=>row.score).sort((a,b)=>b.score-a.score);
      return {items,mode:state.settings.embedding_provider_id && records.some(r=>r.embedded)?"hybrid":"lexical",
        reranked:!!state.settings.rerank_provider_id && items.length>1,
        warning:"演示仅模拟检索流程，未调用模型。"};
    }
    if(action==="forget") {
      const before=rows.length;
      rows=rows.filter(row=>scope!=="*" && (row.scope!==scope || (key && row.key!==key)));
      return {deleted:before-rows.length};
    }
    if(action==="import" || action==="reindex") {
      const batch=action==="import"?[0,1,2].map(i=>video(i,library)).filter(r=>!records.some(v=>v.key===r.key)):
        records.filter(r=>!r.embedded);
      if(state.settings.embedding_provider_id) for(const row of batch) row.embedded=1;
      if(action==="import") rows.push(...batch);
      return {...counts(batch),warning:"演示数据，仅保留在当前页面。"};
    }
    const scopes=[...new Set(rows.map(row=>row.scope))].map(id=>({scope:id,...counts(rows.filter(row=>row.scope===id))}));
    return {scope,stats:{...counts(rows),scopes,busy:false,pending:0,warning:""},
      listing:{items:records,total:records.length,page:1,page_size:20}};
  }
  const routes={feeds,memory,journal};
  return (route,data)=>JSON.parse(JSON.stringify(routes[route](data)));
}
