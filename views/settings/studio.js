import { createSourceBrowser, sourceDemo } from "./sources.js";

const get = id => document.getElementById(id);
const stamp = (value) => {
  const seconds = Math.max(0, Math.floor(Number(value) || 0));
  const pair = n => String(n).padStart(2, "0");
  return (seconds >= 3600 ? pair(Math.floor(seconds/3600)) + ":" : "") +
    pair(Math.floor(seconds/60)%60) + ":" + pair(seconds%60);
};
const number = x => Number.isFinite(x) ? x.toLocaleString("zh-CN") : "—";
const titles = {impression:"观看感想", feed_summary:"推荐概述", embedding:"记忆向量", rerank:"记忆重排序", stt:"语音转写", vision:"图片转述", vision_direct:"聊天附图", native_video:"原生视频",
  visual_policy:"画面判断", final:"整理回答", filter:"日报评分", map:"分段阅读", reduce:"汇总笔记",
  library_outline:"生成章节", library_ask:"资料问答", library_compare:"视频对比"};

function download(name, content, mime) {
  const a = document.createElement("a");
  a.download = name;
  a.href = URL.createObjectURL(new Blob([content], {type:mime+";charset=utf-8"}));
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
}

function confirmAction(title, message) {
  const dialog = get("studio-dialog");
  dialog.returnValue = "cancel";
  get("studio-verify").textContent = title;
  get("studio-warn").textContent = message;
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), {once:true});
    dialog.showModal();
  });
}

export function createStudio({apiPost, textNode: node, showFeedback, errorText, formatTime, formatMediaBytes,
                              refreshStatus, isUsable, status}) {
  let tab = "reader", current, pinned, page=1, stars=false, listing, metrics, take=60, wanted="";
  let busy=false, generation=0, query="", usageEpoch=0;
  const ask = (action, data={}) => apiPost("library",{action,...data});
  const text = (id, value) => { get(id).textContent = value; };
  function sync() {
    document.querySelectorAll("[data-studio]").forEach(el=>{
      el.disabled = !isUsable() || (busy && el.closest("#library-workspace"));
    });
    if (isUsable() && !busy) {
      get("lib-prev").disabled = page <= 1;
      get("lib-next").disabled = !listing || page * listing.page_size >= listing.total;
      get("lib-outline").disabled = !!current?.outline || !status().settings.enabled;
      get("lib-send").disabled = !status().settings.enabled;
      get("batch-form").querySelector("button").disabled = !status().settings.enabled;
    }
    get("usage-export").disabled = !isUsable() || !metrics;
    get("usage-reset").disabled = !isUsable() || !metrics?.stats?.events;
    get("host-export").disabled = !isUsable() || !status()?.compatibility;
    sources.sync(busy);
    if(tab==="usage") health();
  }
  function forget() {
    generation++;
    sources.forget();
    usageEpoch++;
    current = pinned = listing = metrics = undefined;
    query=wanted="";
    stars=false;
    page=1;
    for(const id of ["lib-query","lib-question","lib-filter","batch-urls"]) get(id).value="";
    for(const id of ["lib-list","lib-segments","lib-answer","lib-reference","lib-title","lib-source",
                     "lib-notes","lib-meta","lib-outline-text","usage-table","usage-cards","batch-result"]) text(id,"");
    get("lib-detail").hidden=true;
    get("lib-empty").hidden=false;
    text("lib-total","0");
    text("lib-page","");
    text("lib-stars","☆ 标星 0");
    text("usage-note","");
    get("lib-stars").setAttribute("aria-pressed","false");
    sync();
  }
  async function run(fn) {
    if (busy || !isUsable()) return;
    const id=generation;
    busy=true;
    sync();
    try { await fn(()=>id===generation); }
    catch (err) { if(id===generation) showFeedback(errorText(err),true); }
    finally { busy=false; sync(); }
  }
  function renderCatalog() {
    const list=get("lib-list");
    list.replaceChildren();
    text("lib-total",listing.total);
    text("lib-stars",(stars?"★ ":"☆ ")+"标星 "+listing.starred_count);
    get("lib-stars").setAttribute("aria-pressed", String(stars));
    text("lib-page",page+" / "+Math.max(1,Math.ceil(listing.total/listing.page_size)));
    for (const row of listing.items) {
      const option=node("button","","lib-entry");
      option.type="button";
      option.setAttribute("data-studio","");
      option.setAttribute("aria-pressed",String(row.key===current?.key));
      option.append(node("small",(row.starred?"★  ":"")+row.author+" · P"+row.page+" · "+stamp(row.duration)),
        node("strong",row.title),node("span",row.snippet || row.bvid));
      option.onclick=()=>run(valid=>select(row.key,valid,true));
      list.append(option);
    }
    if(!listing.items.length) list.append(node("p",stars||query?"没有符合条件的资料，请调整筛选。":"暂无阅读记录","empty-state"));
  }
  function renderSegments() {
    const key=get("lib-filter").value.trim().toLocaleLowerCase();
    const rows=(current?.segments||[]).filter(s=>!key||s.text.toLocaleLowerCase().includes(key));
    const list=get("lib-segments");
    list.replaceChildren();
    for (const s of rows.slice(0,take)) {
      const row=node("div","","lib-line");
      const button=node("button",stamp(s.start),"text-link");
      button.title="在画面测试中定位到这一时刻";
      button.onclick=()=>{
        get("video-url").value=current.url;
        get("test-session").value="";
        get("visual-question").value=stamp(s.start)+" 画面中有什么？";
        get("reader-tab").click();
        get("visual-question").focus();
        get("visual-test-form").scrollIntoView({block:"center"});
        showFeedback("已填入链接和时刻。点击「测试看画面 / OCR」后才会请求图片。");
      };
      row.append(button,node("span",s.text));
      list.append(row);
    }
    if (!rows.length) list.append(node("p","没有匹配的字幕。","field-hint"));
    get("lib-more").hidden=rows.length<=take;
    text("lib-more","继续显示 · 剩余 "+Math.max(0,rows.length-take)+" 条");
  }
  function compareState() {
    const comparing=pinned && pinned.key!==current?.key;
    get("lib-vs").hidden=!pinned;
    text("lib-reference",pinned ? "已选《"+pinned.title+"》P"+pinned.page+" 作为 A"+(comparing?"，当前视频为 B。":"，请从列表选择另一条视频。"):"");
    text("lib-pin",pinned?.key===current?.key?"取消选择":"选作对比");
    text("lib-send",comparing?"对比两条 →":"提问 →");
    text("lib-ask-label",comparing?"想比较什么？留空可直接对比":"基于这条视频提问");
    get("lib-question").required=!comparing;
  }
  function renderDetail(item) {
    const changed=current?.key!==item?.key;
    current=item;
    get("lib-empty").hidden=!!item;
    get("lib-detail").hidden=!item;
    if(changed) {
      take=60;
      get("lib-filter").value=get("lib-question").value="";
      get("lib-answer").hidden=true;
      text("lib-answer","");
    }
    if(!item) return;
    text("lib-title",item.title);
    text("lib-source",(item.source.startsWith("subtitle")?"平台字幕":"语音转写")+"  /  "+item.bvid+"  /  P"+item.page);
    text("lib-meta",[item.author,item.part_title,stamp(item.duration),item.segment_count+" 段",formatTime(item.updated_at)].filter(Boolean).join("  ·  "));
    text("lib-fav",item.starred?"★ 已标星":"☆ 标星");
    text("lib-notes",[item.summary,item.visual_note].filter(Boolean).join("\n\n")||"尚无阅读笔记。");
    text("lib-outline-text",item.outline||"");
    get("lib-chapters").hidden=!item.outline;
    text("lib-outline",item.outline?"已生成章节":"生成章节");
    renderSegments();
    compareState();
  }
  async function select(key,valid,focus=false) {
    const res=key?await ask("detail",{key}):null;
    if(!valid()) return;
    renderDetail(res?.item);
    renderCatalog();
    if(focus && window.matchMedia("(max-width:760px)").matches) get("lib-paper").focus();
  }
  async function load(valid) {
    const result=await ask("list",{query,page,page_size:8,starred:stars});
    if (!valid()) return;
    if (page>1 && !result.items.length) { page=1; return load(valid); }
    listing=result;
    const key=wanted || (listing.items.some(x=>x.key===current?.key)?current.key:listing.items[0]?.key);
    wanted="";
    renderCatalog();
    try { await select(key,valid); }
    catch(error) { if(valid()) renderDetail(null); throw error; }
  }
  get("lib-search").onsubmit=e=>{e.preventDefault(); query=get("lib-query").value.trim(); page=1; run(load);};
  get("lib-stars").onclick=()=>{stars=!stars;page=1;run(load);};
  get("lib-refresh").onclick=()=>run(load);
  get("lib-prev").onclick=()=>{page=Math.max(1,page-1);run(load);};
  get("lib-next").onclick=()=>{page++;run(load);};
  get("lib-more").onclick=()=>{take+=60;renderSegments();};
  get("lib-filter").oninput=()=>{take=60;renderSegments();};
  get("lib-pin").onclick=()=>{
    pinned=pinned?.key===current.key?null:{key:current.key,title:current.title,page:current.page};
    get("lib-answer").hidden=true;compareState();
  };
  get("lib-unpin").onclick=()=>{pinned=null;get("lib-answer").hidden=true;compareState();};
  get("lib-fav").onclick=()=>run(async valid=>{
    await ask("star",{key:current.key,starred:!current.starred});
    if(valid()) await load(valid);
  });
  get("lib-remove").onclick=()=>run(async valid=>{
    if(!await confirmAction("移除这条资料？","删除《"+current.title+"》的本地缓存、章节和标星，保留任务、日报和单独保存的长期记忆。")||!valid()) return;
    await ask("delete",{key:current.key});
    if(!valid()) return;
    if(pinned?.key===current.key) pinned=null;
    renderDetail(null);
    await load(valid);
    showFeedback("已从本地资料库移除。");
  });
  for(const format of ["md","srt"]) get("lib-"+format).onclick=()=>run(async valid=>{
    const res=await ask("export",{key:current.key,format});
    if(valid()) download(res.filename,res.content,res.mime);
  });
  get("lib-outline").onclick=()=>run(async valid=>{
    text("lib-outline","正在整理…");
    try {
      const res=await ask("outline",{key:current.key});
      if(valid()) { renderDetail(res.item); get("lib-chapters").open=true; }
    } finally { text("lib-outline",current?.outline?"已生成章节":"生成章节"); }
  });
  get("lib-ask").onsubmit=e=>{
    e.preventDefault();
    run(async valid=>{
      const pair=pinned && pinned.key!==current.key;
      const body={key:current.key,question:get("lib-question").value.trim()};
      if(pair) body.other_key=pinned.key;
      text("lib-send","正在阅读…");
      get("lib-answer").hidden=true;
      try {
        const res=await ask(pair?"compare":"ask",body);
        if(valid()) {text("lib-answer",res.answer);get("lib-answer").hidden=false;}
      } finally { compareState(); }
    });
  };
  async function batch(urls,valid) {
    if(!urls.length || urls.length>20) throw new Error("单批支持 1–20 行，每行一个视频。");
    const result=await apiPost("batch",{urls});
    if(valid()) await refreshStatus();
    return result;
  }
  get("batch-form").onsubmit=e=>{
    e.preventDefault();
    run(async valid=>{
      const urls=get("batch-urls").value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);
      const res=await batch(urls,valid);
      if(!valid()) return;
      text("batch-result",["已加入 "+res.tasks.length+" 个阅读任务。",...res.skipped.map(x=>"第 "+x.line+" 行 · "+x.reason)].join("\n"));
      get("batch-urls").value=res.skipped.map(x=>urls[x.line-1]).join("\n");
    });
  };
  get("batch-tasks").onclick=()=>{get("reader-tab").click();get("tasks-heading").scrollIntoView({block:"center"});};

  function health() {
    const s=status();
    const rows=s.tasks||[], configs=s.settings||{};
    const checks=[
      ["B 站",s.account?.logged_in?"已登录":s.account?.logged_in===null?"待确认":"未登录"],
      ["FFmpeg",s.diagnostics?.ffmpeg?"可用":"未检测到"],
      ["模型",(s.providers?.chat||[]).length+" 个聊天 · "+(s.providers?.stt||[]).length+" 个 STT"],
      ["队列",rows.filter(t=>t.status==="running").length+" 处理中 · "+rows.filter(t=>t.status==="queued").length+" 等待中"],
      ["画面",!configs.visual_enabled?"关闭":(configs.visual_sampling==="adaptive"?"分段精读":configs.visual_sampling==="scene"?"智能采样":"均匀采样")+" · "+configs.visual_frames_per_minute+" 帧/分"],
      ["原生视频",!configs.native_video_provider_id?"未选择模型":configs.native_video_auto && configs.visual_enabled && configs.visual_auto_enabled?"支持按需试读":"手动试读"],
    ];
    const host=s.compatibility;
    if (host) {
      const failed=Object.keys(host.checks).filter(key=>!host.checks[key]);
      const persona={session:"会话配置",conversation:"对话记录"}[host.persona_api]||"未识别";
      checks.push(["AstrBot",host.astrbot],["Python",host.python],["人格来源",persona]);
      const check=failed.length?"请核对接口 · "+failed.join("、"):"基础接口检查通过";
      const tested=host.verified?"当前版本已做加载测试":"当前版本尚未做加载测试，已测 "+host.verified_versions.join("、");
      text("host-result",check+"。"+tested+"。仅检查本机接口，不调用模型或查询更新。");
    } else text("host-result","当前插件未返回环境检查信息。");
    const box=get("usage-health");
    box.replaceChildren();
    text("usage-state", configs.enabled?"插件已启用":"插件已关闭");
    for(const [label,value] of checks) {
      const item=node("div","");
      item.append(node("span",label),node("strong",value));
      box.append(item);
    }
  }
  function usageTable() {
    const dest=get("usage-table"), view=get("usage-view").value;
    dest.replaceChildren();
    const rows=metrics?.[view]||[];
    if(!rows.length){dest.append(node("p","此周期没有对应记录。","empty-state"));return;}
    const table=node("table","");
    const heading=node("tr","");
    for(const col of [view==="videos"?"视频":view==="providers"?"服务与用途":"调用时间与用途","输入","输出","总 token","图 / 帧","耗时"]) heading.append(node("th",col));
    table.createTHead().append(heading);
    const tbody=table.createTBody();
    for(const row of rows) {
      const tr=node("tr",""),first=node("td","");
      const kind=titles[row.kind]||row.kind;
      if(view==="videos") first.append(node("strong",row.title||row.bvid),node("small",(row.title?row.bvid+" · ":"")+"P"+row.page+" · "+row.events+" 条记录"));
      else if(view==="providers") first.append(node("strong",kind+" · "+row.events+" 次"),node("small",row.provider||"跟随会话"));
      else first.append(node("strong",formatTime(row.ts)+" · "+kind),node("small",[row.provider,row.title||row.bvid].filter(Boolean).join(" · ")));
      tr.append(first);
      for(const value of [number(row.prompt),number(row.output),number(row.total),
                         row.images+" / "+row.frames, row.elapsed?number(row.elapsed)+" s":"—"]) tr.append(node("td",value));
      tbody.append(tr);
    }
    dest.append(table);
  }
  function showUsage(report) {
    metrics=report;
    const box=get("usage-cards"), s=report.stats;
    box.replaceChildren();
    for(const [title,value,note] of [
      ["已报告 token",number(s.total),number(s.reported)+" 次带总用量"],
      ["模型调用",number(s.model_calls),"另有 "+number(s.stt_calls)+" 次语音转写"],
      ["提交图片",number(s.images),"对应 "+number(s.frames)+" 帧"],
      ["原生视频",number(s.seconds)+" s","媒体合计 "+formatMediaBytes(s.media_bytes)],
    ]) {
      const cell=node("div","");
      cell.append(node("span",title),node("strong",value),node("small",note));
      box.append(cell);
    }
    text("usage-note","仅统计插件直接调用并返回的服务。聊天附图计入图片数，宿主最终对话的 token 不计入。未报告的用量记作 —，不估算费用。图片按编码数据统计，音视频按文件大小统计。");
    usageTable();
    health();
    sync();
  }
  async function usage(clear=false) {
    if(!isUsable()) return;
    const id=++usageEpoch;
    try {
      const report=await apiPost("usage",{days:Number(get("usage-days").value),clear});
      if (id===usageEpoch) showUsage(report);
    } catch(err) {if(id===usageEpoch) showFeedback(errorText(err),true);}
  }
  get("usage-days").onchange=()=>usage();
  get("usage-refresh").onclick=()=>{refreshStatus();usage();};
  get("usage-view").onchange=usageTable;
  get("usage-export").onclick=()=>download("bili-usage-"+metrics.days+"d.json",JSON.stringify(metrics,null,2),"application/json");
  get("host-export").onclick=()=>{
    const {version,compatibility,diagnostics}=status();
    const report={plugin:version,host:compatibility,ffmpeg:!!diagnostics?.ffmpeg,local_whisper:!!diagnostics?.local_whisper};
    download("bili-environment.json",JSON.stringify(report,null,2),"application/json");
  };
  get("usage-reset").onclick=async()=>{
    const id=generation;
    if (await confirmAction("清空全部统计？","所有周期的用量记录都会移除，视频资料、设置和日报保持不变。") && id===generation) await usage(true);
  };
  function refresh() {
    if(tab==="usage") usage();
    if(tab==="library") run(load);
  }
  document.addEventListener("bili-tab",e=>{tab=e.detail;refresh();});
  function open(key) {
    if(busy) {showFeedback("资料库仍在处理，请稍后再打开。");return;}
    wanted=key;
    page=1;
    query=get("lib-query").value="";
    stars=false;
    get("library-tab").click();
    get("library-tab").scrollIntoView({block:"start"});
  }
  const sources=createSourceBrowser({apiPost,textNode:node,errorText,isUsable,status,run,batch});
  sync();
  return {sync,refresh,open,forget,confirmAction};
}

export function studioDemo(state) {
  let demoRows = [
    ["一块芯片，是怎样制造出来的？","微观制造","光刻把电路图案转移到晶圆表面。","薄膜沉积与刻蚀决定了结构的形状。","最后通过封装测试，验证芯片是否满足设计要求。"],
    ["用一个小实验，理解注意力机制","模型实验室","我们先看一个词在不同语境下的含义。","查询与键的相似度决定了权重。","最后把每个值按权重相加。"],
    ["海风、旧街与城市慢行","周末影像馆","早上从海边的码头出发。","穿过老街后，能看到沿海岸线铺开的步道。","最后在灯塔旁拍下日落。"],
  ].map(([title,author,...lines],i)=>{
    const bvid="BV1xx411c7m"+["D","E","F"][i];
    return {key:bvid+":1",bvid,title,author,source:"subtitle",page:1,url:"https://www.bilibili.com/video/"+bvid,
      updated_at:Date.now()/1000-i*600,duration:96,segment_count:3,starred:i===1,summary:lines.join("\n"),
      snippet:lines[0],segments:lines.map((text,j)=>({text,start:j*32,end:(j+1)*32}))};
  });
  let cleared=false;
  return (route,data)=>{
    if(route==="sources") return sourceDemo(data);
    if(route==="usage") {
      if(data.clear) cleared=true;
      const row={kind:"vision",provider:"演示模型",images:4,frames:12,total:1320,prompt:1110,output:210,
        title:demoRows[0]?.title||"示例",page:1,bvid:"BV1xx411c7mD",media_bytes:481280,seconds:0,
        ts:Date.now()/1000,elapsed:3.76,events:1,reported:1,model_calls:1,stt_calls:0};
      const entries=cleared?[]:[row];
      return {days:data.days,stats:cleared?{images:0,frames:0,model_calls:0,events:0,reported:0,seconds:0,stt_calls:0,media_bytes:0}:row,providers:entries,videos:entries,recent:entries};
    }
    if(route==="batch") {
      const tasks=data.urls.map((url,i)=>({url,title:"演示任务 "+(i+1),status:"queued",id:"batch"+Date.now()+i}));
      state.tasks.unshift(...tasks);
      return {tasks,skipped:[]};
    }
    const {key,action}=data;
    if(action==="list") {
      const filtered=demoRows.filter(x=>(!data.starred||x.starred)&&[x.title,x.author,x.summary,x.bvid].some(v=>v.includes(data.query)));
      return {items:filtered,total:filtered.length,page:1,page_size:8,starred_count:demoRows.filter(x=>x.starred).length};
    }
    const item=demoRows.find(x=>x.key===key);
    if(!item) throw new Error("找不到演示资料。");
    if(action==="delete"){demoRows=demoRows.filter(x=>x.key!==key);return {ok:true};}
    if(action==="star")item.starred=data.starred;
    if(action==="outline")item.outline=item.segments.map(s=>stamp(s.start)+"  "+s.text).join("\n");
    if(action==="export") return {filename:"demo."+data.format,mime:"text/plain",content:data.format==="srt"?
      item.segments.map((s,i)=>(i+1)+"\n00:"+stamp(s.start)+",000 --> 00:"+stamp(s.end)+",000\n"+s.text+"\n").join("\n"):"# "+item.title+"\n\n"+item.summary};
    if(action==="ask")return {answer:"【演示】00:32 的例子提到，"+item.segments[1].text};
    if(action==="compare")return {answer:"【演示】两条视频从不同角度切入。\n第一条 · "+demoRows.find(x=>x.key===data.other_key)?.snippet+"\n第二条 · "+item.snippet};
    return {item};
  };
}
