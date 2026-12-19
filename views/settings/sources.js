const types = {
  up: ["UP 主投稿", "输入 UID 或 B 站空间链接", "查看投稿"],
  parts: ["视频分 P", "输入 BV 号、av 号或视频链接", "查看分 P"],
  later: ["稍后再看", "", "查看列表", "读取当前 B 站账号的稍后再看，需要登录。"],
  folders: ["我的收藏夹", "", "查看收藏夹", "选择当前账号创建的收藏夹，需要登录。"],
  hot: ["综合热门", "", "查看热门", "查看 B 站当前的综合热门视频。"],
  weekly: ["每周必看", "", "查看本期", "查看 B 站最新一期每周必看。"],
};
const limit = 20;

function videoTitle(row) {
  return row.part_title || row.page > 1 ? "P" + row.page + " · " + (row.part_title || row.title) : row.title;
}

function metadata(row) {
  const seconds = Math.floor(row.duration);
  const time = seconds > 0 ? [Math.floor(seconds/3600) || null, Math.floor(seconds/60)%60, seconds%60]
    .filter(value => value !== null).map(value => String(value).padStart(2, "0")).join(":") : "";
  const date = row.published_at ? new Date(row.published_at * 1000).toLocaleDateString("zh-CN") : "";
  return [row.part_title && row.title, row.author, time, date].filter(Boolean).join(" · ") || row.bvid;
}

export function createSourceBrowser({apiPost, textNode: node, errorText, isUsable, status, run, batch}) {
  const panel = document.getElementById("sources-panel");
  const make = (tag, id, text="", css="") => {
    const el = node(tag, text, css);
    el.id = "source-" + id;
    return el;
  };
  const button = (id, text, css="text-link") => {
    const el = make("button", id, text, css);
    el.type = "button";
    return el;
  };
  const heading = node("div", "", "panel-heading");
  const title = node("div", "");
  title.append(node("span", "SOURCES", "section-number"), make("h2", "heading", "从 B 站导入"));
  heading.append(title, node("span", "每批最多 20 条", "field-hint"));
  panel.setAttribute("aria-labelledby", "source-heading");

  const form = make("form", "form");
  const kind = make("select", "kind");
  kind.setAttribute("aria-label", "视频来源");
  for (const [key, [name]] of Object.entries(types)) {
    const option = node("option", name);
    option.value = key;
    kind.append(option);
  }
  const value = make("input", "value");
  value.type = "text";
  value.maxLength = 4096;
  value.autocomplete = "off";
  const hint = make("span", "hint", "", "field-hint");
  const load = button("load", "", "button secondary");
  load.type = "submit";
  form.append(kind, value, hint, load);

  const results = make("div", "results");
  const tools = node("div", "", "studio-line");
  const label = make("strong", "label");
  const back = button("back", "返回收藏夹");
  const all = button("all", "全选本页");
  tools.append(label, back, all);
  const list = make("div", "list");
  const pager = make("div", "pager");
  const prev = button("prev", "上一页");
  const page = make("span", "page");
  const next = button("next", "下一页");
  pager.append(prev, page, next);
  results.append(tools, list, pager);

  const footer = make("div", "footer", "", "studio-line");
  const basket = make("details", "basket");
  const summary = make("summary", "summary");
  const chosen = make("div", "chosen");
  basket.append(summary, chosen);
  const actions = node("div", "", "studio-actions");
  const clear = button("clear", "清空选择");
  const submit = button("import", "加入阅读队列", "button primary");
  actions.append(clear, submit);
  footer.append(basket, actions);
  const note = make("p", "result", "", "field-hint");
  note.setAttribute("role", "status");
  panel.replaceChildren(heading, form, results, footer, note);

  const selected = new Map();
  let busy = false, generation = 0, listing, folderPage = 1, choices = [];
  const tell = (message, error=false) => {
    note.textContent = message;
    note.className = error ? "field-hint source-error" : "field-hint";
  };
  const ready = () => isUsable() && status().settings.enabled && !busy;
  function sync(locked=busy) {
    busy = locked;
    const off = !ready();
    for (const el of panel.querySelectorAll("input,select,button")) el.disabled = off;
    load.disabled = off || (value.required && !value.value.trim());
    prev.disabled = off || !listing || listing.page === 1;
    next.disabled = off || !listing?.has_more;
    submit.disabled = off || !selected.size;
    const full = selected.size === limit;
    for (const [row, checkbox] of choices) {
      checkbox.checked = selected.has(row.url);
      checkbox.disabled = off || (full && !checkbox.checked);
    }
    const checked = choices.filter(([, input]) => input.checked).length;
    all.textContent = checked === choices.length || (full && checked) ? "取消本页" : "全选本页";
    all.disabled = off || !choices.length || (full && !checked);
  }

  function renderBasket() {
    footer.hidden = !selected.size;
    summary.textContent = "已选 " + selected.size + " / " + limit + " · 查看明细";
    chosen.replaceChildren();
    for (const [url, row] of selected) {
      const item = node("div", "", "source-picked");
      const remove = node("button", "移除", "text-link");
      remove.type = "button";
      remove.setAttribute("aria-label", "移除 " + videoTitle(row));
      remove.onclick = () => change(url);
      item.append(node("span", videoTitle(row)), remove);
      chosen.append(item);
    }
    sync();
  }

  function change(url, row) {
    if (!ready()) return;
    if (row && selected.size < limit) selected.set(url, row);
    else selected.delete(url);
    tell(selected.size === limit ? "已选满 20 条，请先提交或移除部分视频。" : "");
    renderBasket();
  }

  function renderResults(data) {
    listing = data;
    results.hidden = !data;
    choices = [];
    list.replaceChildren();
    label.textContent = page.textContent = "";
    if (!data) return;
    const folders = data.action === "folders";
    if (folders) folderPage = data.page;
    label.textContent = data.label + " · 本页 " + data.items.length + (folders ? " 个" : " 条");
    page.textContent = "第 " + data.page + " 页";
    pager.hidden = data.page === 1 && !data.has_more;
    back.hidden = data.action !== "favorites";
    all.hidden = folders || !data.items.length;
    for (const row of data.items) {
      if (folders) {
        const open = node("button", "", "source-folder");
        open.type = "button";
        open.append(node("strong", row.title), node("span", row.count + " 条 ›"));
        open.onclick = () => browse("favorites", row.id);
        list.append(open);
      } else {
        const option = node("label", "", "source-choice");
        const checkbox = node("input", "");
        checkbox.type = "checkbox";
        checkbox.onchange = () => change(row.url, checkbox.checked ? row : null);
        const description = node("span", "");
        description.append(node("strong", videoTitle(row)), node("small", metadata(row)));
        option.append(checkbox, description);
        list.append(option);
        choices.push([row, checkbox]);
      }
    }
    if (!data.items.length) list.append(node("p", folders ? "当前账号没有收藏夹。" : "本页没有可导入的视频。", "field-hint"));
    list.scrollTop = 0;
  }

  function resetForm() {
    const [, placeholder, caption, intro] = types[kind.value];
    value.value = "";
    value.placeholder = placeholder;
    value.setAttribute("aria-label", placeholder || "来源参数");
    value.required = !!placeholder;
    value.hidden = !placeholder;
    hint.hidden = !!placeholder;
    hint.textContent = intro || "";
    load.textContent = caption;
    renderResults();
    tell("");
    sync();
  }

  function request(message, fn) {
    if (!ready()) return;
    const id = generation;
    return run(async valid => {
      const current = () => valid() && id === generation;
      tell(message);
      try { await fn(current); }
      catch (err) { if (current()) tell(errorText(err), true); }
    });
  }

  function browse(action, input, page=1) {
    return request("正在读取列表…", async current => {
      const data = await apiPost("sources", {action, value:input, page});
      if (!current()) return;
      if (data?.action !== action || data.page !== page || !Array.isArray(data.items)) {
        throw new Error("来源列表返回格式异常，请重试。");
      }
      renderResults({...data, input});
      tell("");
    });
  }

  kind.onchange = resetForm;
  value.oninput = () => { renderResults(); tell(""); sync(); };
  form.onsubmit = event => {
    event.preventDefault();
    if (!load.disabled) return browse(kind.value, value.value.trim());
  };
  prev.onclick = () => browse(listing.action, listing.input, listing.page-1);
  next.onclick = () => browse(listing.action, listing.input, listing.page+1);
  back.onclick = () => browse("folders", "", folderPage);
  all.onclick = () => {
    const remove = selected.size === limit || choices.every(([row]) => selected.has(row.url));
    for (const [row] of choices) {
      if (remove) selected.delete(row.url);
      else if (selected.size < limit) selected.set(row.url, row);
    }
    tell(selected.size === limit ? "已选满 20 条，请先提交或移除部分视频。" : "");
    renderBasket();
  };
  clear.onclick = () => { selected.clear(); renderBasket(); tell(""); };
  submit.onclick = () => request("正在加入阅读队列…", async current => {
    const urls = [...selected.keys()];
    const res = await batch(urls, current);
    if (!current()) return;
    const skipped = new Map(res.skipped.map(item => [urls[item.line-1], item.reason]));
    if (skipped.has(undefined) || res.tasks.length + skipped.size !== urls.length) {
      throw new Error("入队结果不完整，请先核对最近任务。");
    }
    for (const url of urls) if (!skipped.has(url)) selected.delete(url);
    renderBasket();
    const lines = ["已加入 " + res.tasks.length + " 个阅读任务。"];
    if (skipped.size) lines.push("以下视频仍保留勾选，可稍后重试。");
    for (const [url, reason] of skipped) lines.push(videoTitle(selected.get(url)) + " · " + reason);
    tell(lines.join("\n"), !!skipped.size);
  });

  function forget() {
    generation++;
    selected.clear();
    basket.open = false;
    folderPage = 1;
    kind.value = "up";
    resetForm();
    renderBasket();
  }
  forget();
  return {sync, forget};
}

// All preview data stays in the browser, including the simulated private lists.
export function sourceDemo({action, value, page=1}) {
  const folders = [{id:"1", title:"技术笔记", count:23}, {id:"2", title:"周末片单", count:5}];
  const folder = folders.find(row => row.id === value);
  const label = action === "favorites" ? folder?.title : types[action][0];
  const total = action === "favorites" ? folder.count : action === "parts" ? 6 : 23;
  const titles = ["芯片里的微观世界", "理解注意力机制", "城市漫步与光影", "从声音看波形"];
  const rows = action === "folders" ? folders : Array.from({length:total}, (_, i) => {
    const parts = action === "parts";
    const bvid = "BV1xx411c7m" + String.fromCharCode(68 + (parts ? 0 : i));
    const part = parts ? i + 1 : 1;
    return {bvid, page:part, url:"https://www.bilibili.com/video/" + bvid + "?p=" + part,
      title:parts ? "芯片制造入门" : titles[i%titles.length] + " · 第 " + (i+1) + " 集",
      part_title:parts ? ["从硅片开始","光刻","刻蚀","薄膜沉积","封装","测试"][i] : "",
      author:"明日实验室", duration:135+i*24, published_at:Math.floor(Date.now()/1000)-i*86400};
  });
  return {action, label, page, page_size:limit, has_more:page*limit<rows.length,
    items:rows.slice((page-1)*limit, page*limit)};
}
