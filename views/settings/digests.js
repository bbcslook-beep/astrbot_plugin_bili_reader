const $ = (id) => document.getElementById(id);
const DAY_LABELS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
const DAY_PRESETS = { 每天: [1, 2, 3, 4, 5, 6, 7], 周一至周五: [1, 2, 3, 4, 5], 周末: [6, 7] };

function scheduleLabel(days = DAY_PRESETS.每天) {
  const preset = Object.entries(DAY_PRESETS).find(([, values]) => values.join() === days.join());
  return preset?.[0] || days.map((day) => DAY_LABELS[day - 1]).join("、") || "未选择运行日期";
}

const PLAN_DEFAULTS = {
  id: "", name: "我的 B 站日报", enabled: false, keywords: [], targets: [],
  time: "09:00", timezone: "Asia/Shanghai", weekdays: DAY_PRESETS.每天, lookback_days: 3, candidate_limit: 8,
  max_items: 3, min_score: 70,
  criteria: "内容具体、有信息量，优先保留能提供新知识或实用方法的视频。",
  include_keywords: [], exclude_keywords: [], allow_asr: false, allow_visual: false,
  report_format: "full", writing_style: "",
  max_video_minutes: 30, dedupe_days: 14,
};
const BOUNDS = {
  lookback_days: [1, 30], candidate_limit: [1, 30], max_items: [1, 10],
  min_score: [0, 100], max_video_minutes: [1, 240], dedupe_days: [1, 180],
};
const ACTIVE = new Set(["queued", "building", "delivering"]);
const RUN_STATUS = {
  queued: ["等待开始", "neutral"], building: ["正在阅读", "success"],
  ready: ["待投递", "warning"], delivering: ["正在投递", "success"],
  partial: ["部分投递失败", "warning"], completed: ["已完成", "success"],
  failed: ["失败", "danger"], interrupted: ["已中断", "warning"],
  cancelled: ["已取消", "neutral"], uncertain: ["投递待核对", "warning"],
};
const DELIVERY_STATUS = {
  pending: ["待投递", "neutral"], sending: ["发送中", "success"],
  delivered: ["已投递", "success"], sent: ["已投递", "success"],
  completed: ["已投递", "success"], failed: ["失败", "danger"],
  retryable: ["待重试", "warning"], retry: ["待重试", "warning"],
  cancelled: ["已取消", "neutral"], uncertain: ["待核对", "warning"],
};

// Only export the generated report. Targets, diagnostics and private preferences stay in the dashboard.
function reportMarkdown(report) {
  const lines = String(report).trim().split(/\r?\n/);
  return lines.map((line, index) => {
    if (/^https:\/\/www\.bilibili\.com\/video\/BV[a-zA-Z0-9]{10}(\?p=\d+)?$/.test(line)) {
      return "[在 B 站观看](" + line + ")";
    }
    const text = line.trim().replace(/([\\\x60*_\[\]{}()!<>#+|~&$-])/g, "\\$1");
    if (!index) return "# " + text;
    return /^\d+\. /.test(text) ? "## " + text : text;
  }).filter(Boolean).join("\n\n") + "\n";
}

function downloadReport(run) {
  const link = document.createElement("a");
  const content = reportMarkdown(run.report);
  link.download = "bili-digest-" + String(run.id).replace(/[^a-z0-9_-]/gi, "") + ".md";
  link.href = URL.createObjectURL(new Blob([content], { type: "text/markdown;charset=utf-8" }));
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

function sourceLabel(video) {
  if (video.source === "visual_sample") return "仅稀疏采样画面，无完整文字。采样时刻：" + (video.sample_times || []).join("、");
  if (video.source === "astrbot_stt") return "完整音频转写";
  if (String(video.source).startsWith("subtitle")) return "完整平台字幕";
  return String(video.source);
}

export function createDigestWorkspace(deps) {
  const { apiGet, apiPost, textNode, showFeedback, errorText, safeHttpUrl, formatTime, isUsable, canPoll, onOpenReader } = deps;
  let active = false;
  let disposed = false;
  let loading = false;
  let timer = null;
  let loaded = false;
  let selectedId = "";
  let editorInitialized = false;
  let dirty = false;
  let saving = false;
  let searching = false;
  let previewing = false;
  let deleting = false;
  let state = { subscriptions: [], runs: [], sessions: [], timezones: ["Asia/Shanghai"] };
  const busyRuns = new Set();
  const busyVideos = new Set();
  let runsSignature = "";
  let sessionsSignature = "";
  let visibleRunLimit = 10;

  const week = textNode("fieldset", "", "targets-fieldset");
  week.id = "subscription-weekdays";
  const shortcuts = textNode("div", "", "account-actions");
  const days = textNode("div", "", "account-actions");
  week.append(textNode("legend", "运行日期（可多选）"), shortcuts, days);
  $("subscription-time").closest(".schedule-grid").before(week);
  const dayInputs = DAY_LABELS.map((name, index) => {
    const label = textNode("label", "", "target-option");
    label.style.border = "0";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = String(index + 1);
    input.id = "subscription-day-" + input.value;
    input.setAttribute("data-digest-control", "");
    label.append(input, textNode("span", name));
    days.append(label);
    return input;
  });
  function setDays(values) {
    dayInputs.forEach((input) => { input.checked = values.includes(Number(input.value)); });
  }
  function checkedDays() {
    return dayInputs.filter((input) => input.checked).map((input) => Number(input.value));
  }
  Object.entries(DAY_PRESETS).forEach(([name, values]) => {
    const button = textNode("button", name, "text-link");
    button.type = "button";
    button.setAttribute("data-digest-control", "");
    button.addEventListener("click", () => {
      setDays(values);
      dirty = true;
      updateAvailability();
    });
    shortcuts.append(button);
  });

  function sessionLabel(umo) {
    return state.sessions.find((session) => session.umo === umo)?.label || String(umo);
  }

  function checkedTargets() {
    return Array.from($("subscription-targets").querySelectorAll("input:checked")).map((checkbox) => checkbox.value);
  }

  function updateAvailability() {
    document.querySelectorAll("[data-digest-control]").forEach((control) => {
      control.disabled = !isUsable() || (saving && control.closest("#subscription-form") !== null);
    });
    $("search-button").disabled = !isUsable() || searching;
    $("search-button").textContent = searching ? "搜索中…" : "搜索视频 ↗";
    $("subscription-save").disabled = !isUsable() || saving || deleting || (Boolean(selectedId) && !dirty);
    $("subscription-save").textContent = saving ? "保存中…" : "保存订阅 ↗";
    $("subscription-preview").disabled = !isUsable() || !selectedId || dirty || saving || deleting || previewing;
    $("subscription-preview").textContent = previewing ? "正在创建…" : "生成预览";
    $("subscription-delete").disabled = !isUsable() || saving || deleting || previewing;
    $("subscription-delete").textContent = deleting ? "删除中…" : "删除此订阅";
    $("new-subscription").disabled = !isUsable() || saving || deleting;
    $("subscription-save-state").textContent = !isUsable() ? "等待连接 AstrBot"
      : saving ? "正在保存…" : dirty ? "有未保存的修改 · 保存后可生成预览"
        : selectedId ? "已保存 · 生成预览不会投递" : "新计划默认关闭自动投递";
    document.querySelectorAll("[data-select-plan]").forEach((button) => { button.disabled = !isUsable() || saving || deleting; });
    document.querySelectorAll("[data-run-action]").forEach((button) => {
      button.disabled = !isUsable() || busyRuns.has(button.dataset.runId) || button.dataset.unavailable === "true";
    });
    document.querySelectorAll("[data-search-read]").forEach((button) => { button.disabled = !isUsable() || !button.dataset.searchRead || busyVideos.has(button.dataset.searchRead); });
    updateScheduleHint();
  }

  function updateScheduleHint() {
    const enabled = $("subscription-enabled").checked;
    const targets = checkedTargets();
    const weekdays = checkedDays();
    const schedule = scheduleLabel(weekdays);
    Array.from(shortcuts.children).forEach((button) => {
      button.setAttribute("aria-pressed", String(button.textContent === schedule));
    });
    $("subscription-state").textContent = enabled ? "启用后自动投递" : "未启用自动运行";
    $("subscription-state").className = "badge " + (enabled ? "success" : "neutral");
    $("subscription-schedule-hint").classList.toggle("warning", enabled || !weekdays.length);
    $("subscription-schedule-hint").textContent = !weekdays.length
      ? "请至少选择一天。只想手动预览时，保持自动运行关闭即可。"
      : enabled
      ? "保存后，" + schedule + " " + ($("subscription-time").value || "指定时间") + "（" + $("subscription-timezone").value + "）自动搜索、生成日报，并投递到所选的 " + targets.length + " 个会话。"
      : "当前关闭自动运行。可以先生成预览，预览不会发送到会话。";
  }

  function renderTargets(targets = checkedTargets(), force = false) {
    const signature = JSON.stringify(state.sessions);
    if (!force && signature === sessionsSignature) return;
    sessionsSignature = signature;
    $("subscription-targets").replaceChildren();
    state.sessions.forEach((session, index) => {
      if (!session.umo) return;
      const label = textNode("label", "", "target-option");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.id = "digest-target-" + index;
      input.value = String(session.umo);
      input.checked = targets.includes(session.umo);
      input.setAttribute("data-digest-control", "");
      label.append(input, textNode("span", sessionLabel(session.umo)));
      $("subscription-targets").append(label);
    });
    if (!state.sessions.length) $("subscription-targets").append(textNode("p", "尚无可选会话。先在目标群或私聊中向机器人发一条消息，再刷新状态。", "field-hint"));
    const missing = targets.filter((target) => !state.sessions.some((session) => session.umo === target));
    if (missing.length) $("subscription-targets").append(textNode("p", missing.length + " 个原目标当前不可用，请重新选择后保存。", "field-hint danger-text"));
  }

  function renderTimezones(value = $("subscription-timezone").value || "Asia/Shanghai") {
    const zones = [...new Set([...(state.timezones || []), value])].filter(Boolean);
    $("subscription-timezone").replaceChildren(...zones.map((zone) => new Option(zone, zone)));
    $("subscription-timezone").value = value;
  }

  function loadEditor(plan = {}) {
    const values = { ...PLAN_DEFAULTS, ...plan };
    selectedId = String(values.id || "");
    Object.keys(PLAN_DEFAULTS).forEach((key) => {
      if (key === "weekdays") { setDays(values.weekdays); return; }
      const control = $("subscription-" + key);
      if (!control || key === "targets" || key === "timezone") return;
      if (control.type === "checkbox") control.checked = Boolean(values[key]);
      else control.value = Array.isArray(values[key]) ? values[key].join("\n") : values[key];
    });
    renderTimezones(values.timezone);
    renderTargets(values.targets || [], true);
    $("subscription-editor-title").textContent = selectedId ? "编辑订阅" : "新建订阅";
    $("subscription-delete").hidden = !selectedId;
    dirty = false;
    editorInitialized = true;
    renderSubscriptions();
    updateAvailability();
  }

  function selectPlan(id, keyword = "") {
    if (dirty && (id !== selectedId || keyword)) {
      showFeedback("当前订阅有未保存的修改，请先保存，再切换或新建订阅。", true);
      return;
    }
    const plan = state.subscriptions.find((item) => item.id === id);
    loadEditor(plan || {});
    if (keyword) {
      $("subscription-keywords").value = keyword;
      $("subscription-name").value = keyword.slice(0, 65) + " · 日报";
      dirty = true;
      updateAvailability();
    }
  }

  function renderSubscriptions() {
    $("subscription-count").textContent = String(state.subscriptions.length);
    $("subscriptions-list").replaceChildren();
    if (!state.subscriptions.length) {
      const empty = textNode("div", "", "empty-state");
      empty.append(textNode("p", "还没有订阅"), textNode("small", "把关注的关键词，变成每天的阅读计划。"));
      $("subscriptions-list").append(empty);
      return;
    }
    state.subscriptions.forEach((plan) => {
      const card = textNode("button", "", "subscription-card" + (plan.id === selectedId ? " selected" : ""));
      card.type = "button";
      card.dataset.selectPlan = String(plan.id);
      card.setAttribute("aria-pressed", String(plan.id === selectedId));
      card.append(textNode("span", plan.enabled ? "计划已启用" : "手动运行", "badge " + (plan.enabled ? "success" : "neutral")));
      card.append(textNode("strong", String(plan.name || "未命名订阅"), "subscription-card-title"));
      card.append(textNode("span", scheduleLabel(plan.weekdays) + " " + plan.time + " · " + plan.timezone, "subscription-card-schedule"));
      card.append(textNode("span", (plan.keywords || []).join(" / "), "subscription-card-keywords"));
      const recent = state.runs.find((run) => run.subscription_id === plan.id);
      let note = (plan.targets?.length || 0) + " 个投递目标";
      if (plan.next_run_at) note += " · 下次 " + formatTime(plan.next_run_at);
      else if (recent) note += " · 最近" + (RUN_STATUS[recent.status]?.[0] || recent.status);
      card.append(textNode("span", note, "subscription-card-note"));
      if (plan.last_error) card.append(textNode("span", String(plan.last_error), "subscription-card-note danger-text"));
      $("subscriptions-list").append(card);
    });
  }

  function readList(key, maximum) {
    const control = $("subscription-" + key);
    const items = [...new Set(control.value.split(/\r?\n|[，；;]/).map((item) => item.trim()).filter(Boolean))];
    if (items.length > maximum || items.some((item) => item.length > 80 || /[\x00-\x1f]/.test(item))) {
      control.closest("details")?.setAttribute("open", "");
      control.focus();
      throw new Error("关键词每项最多 80 字；" + (key === "keywords" ? "搜索关键词最多 10 组。" : "包含或排除词最多 20 项。"));
    }
    return items;
  }

  function collectPlan() {
    const plan = { id: selectedId };
    Object.keys(PLAN_DEFAULTS).forEach((key) => {
      if (key === "id") return;
      if (key === "targets") { plan.targets = checkedTargets(); return; }
      if (key === "weekdays") { plan.weekdays = checkedDays(); return; }
      const control = $("subscription-" + key);
      if (control.type === "checkbox") plan[key] = control.checked;
      else if (["keywords", "include_keywords", "exclude_keywords"].includes(key)) plan[key] = readList(key, key === "keywords" ? 10 : 20);
      else if (BOUNDS[key]) {
        const value = Number(control.value);
        const [low, high] = BOUNDS[key];
        if (!control.value || !Number.isInteger(value) || value < low || value > high) {
          control.closest("details")?.setAttribute("open", "");
          control.focus();
          const label = document.querySelector('label[for="subscription-' + key + '"]')?.textContent || key;
          throw new Error(label + "：请输入 " + low + "–" + high + " 之间的整数。");
        }
        plan[key] = value;
      } else plan[key] = control.value.trim();
    });
    if (!plan.name || plan.name.length > 100) throw new Error("请填写 100 字以内的订阅名称。");
    if (!plan.keywords.length) throw new Error("至少填写一组搜索关键词。");
    if (!plan.weekdays.length) {
      dayInputs[0].focus();
      throw new Error("请至少选择一个运行日期。");
    }
    if (plan.targets.length > 10) throw new Error("每个订阅最多选择 10 个投递会话。");
    if (plan.enabled && !plan.targets.length) throw new Error("启用自动运行前，请至少选择一个投递会话。");
    if (plan.max_items > plan.candidate_limit) throw new Error("日报推荐条数不能超过候选视频数量。");
    if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(plan.time)) throw new Error("请使用 24 小时制设置每天的运行时间。");
    if (plan.criteria.length > 2000) throw new Error("推荐标准最多 2000 字。");
    if (plan.writing_style.length > 500) throw new Error("撰写偏好最多 500 字。");
    return plan;
  }

  function runTargets(run) {
    const raw = Array.isArray(run.targets) ? run.targets : (run.delivery || []).map((part) => part.target);
    return [...new Set(raw.filter((target) => typeof target === "string" && target))];
  }

  function renderRuns(force = false) {
    const items = state.runs.slice(0, visibleRunLimit);
    const signature = JSON.stringify([items, state.sessions, state.runs.length]);
    if (!force && signature === runsSignature) return;
    runsSignature = signature;
    const open = new Set(Array.from($("digest-runs").querySelectorAll("details[open]")).map((element) => element.dataset.reportId));
    $("digest-run-count").textContent = String(state.runs.length);
    $("load-older-reports").hidden = state.runs.length <= visibleRunLimit;
    $("load-older-reports").textContent = "显示更早的日报（剩余 " + Math.max(0, state.runs.length - visibleRunLimit) + " 份）";
    $("digest-runs").replaceChildren();
    if (!items.length) {
      const empty = textNode("div", "", "empty-state");
      empty.append(textNode("span", "☷"), textNode("p", "日报准备好后，会出现在这里"), textNode("small", "先保存一个订阅，再生成第一份预览。"));
      $("digest-runs").append(empty);
      return;
    }
    items.forEach((run) => {
      const article = textNode("article", "", "digest-run");
      const header = textNode("div", "", "run-header");
      const heading = textNode("div", "", "run-heading");
      heading.append(textNode("h3", String(run.name || "B 站日报")));
      const badges = textNode("div", "", "run-badges");
      const status = RUN_STATUS[run.status] || [String(run.status), "neutral"];
      badges.append(textNode("span", status[0], "badge " + status[1]), textNode("span", run.preview ? "仅预览" : "日报任务", "preview-tag"));
      if (run.report_format === "brief") badges.append(textNode("span", "简报", "preview-tag"));
      heading.append(badges);
      header.append(heading, textNode("time", formatTime(run.created_at)));
      article.append(header);
      if (ACTIVE.has(run.status)) {
        const value = Math.min(100, Math.max(0, Number(run.progress) || 0));
        const stage = textNode("div", "", "task-stage");
        stage.append(textNode("span", String(run.stage || status[0])), textNode("span", Math.round(value) + "%"));
        const track = textNode("div", "", "progress-track");
        const fill = textNode("div", "", "progress-fill");
        fill.style.width = value + "%";
        track.setAttribute("role", "progressbar");
        track.setAttribute("aria-label", "日报处理进度");
        track.setAttribute("aria-valuenow", String(value));
        track.setAttribute("aria-valuemin", "0");
        track.setAttribute("aria-valuemax", "100");
        track.append(fill);
        article.append(stage, track);
      }
      if (run.error) article.append(textNode("p", String(run.error), "task-error"));
      const targets = runTargets(run);
      const counts = run.target_counts;
      if (run.report && targets.length && targets.every((target) => Number.isInteger(counts?.[target]))) {
        const summary = textNode("div", "", "delivery-block");
        summary.append(textNode("p", (run.preview ? "预计投递" : "投递内容") + " · " + targets.length + " 个会话", "delivery-heading"));
        targets.forEach((target) => {
          const row = textNode("div", "", "delivery-row");
          const count = counts[target];
          row.append(
            textNode("span", sessionLabel(target), "delivery-target"),
            textNode("span", count ? count + " 条推荐" : "0 条 · 发送无推荐提示", "badge " + (count ? "success" : "neutral")),
          );
          summary.append(row);
        });
        if (targets.length > 1) summary.append(textNode("p", "各会话分别去重后按评分选取，下面的日报汇总了所有会话的推荐。", "field-hint"));
        if (run.preview) summary.append(textNode("p", "正式投递前会再次排除近期已发的视频。", "field-hint"));
        article.append(summary);
      }
      if (run.report) {
        const details = textNode("details", "", "task-result");
        details.dataset.reportId = String(run.id) + ":report";
        details.open = open.has(details.dataset.reportId);
        details.append(textNode("summary", "阅读这份日报"), textNode("pre", typeof run.report === "string" ? run.report : JSON.stringify(run.report, null, 2)));
        article.append(details);
      }
      const diagnostics = Array.isArray(run.diagnostics) ? run.diagnostics : [];
      const diagnosticDetails = textNode("details", "", "task-result run-diagnostics");
      diagnosticDetails.dataset.reportId = String(run.id) + ":diagnostics";
      diagnosticDetails.open = open.has(diagnosticDetails.dataset.reportId);
      const diagnosticText = diagnostics.map((record, index) => {
        const entry = record && typeof record === "object" ? record : { error: record };
        const label = entry.kind === "skip" ? "已跳过" : entry.kind === "error" ? "处理失败" : "处理记录";
        const lines = [String(index + 1) + ". " + label];
        if (entry.stage) lines.push("阶段：" + String(entry.stage));
        if (entry.keyword) lines.push("关键词：" + String(entry.keyword));
        if (entry.bvid) lines.push("视频：" + String(entry.bvid));
        if (entry.score != null) lines.push("评分：" + String(entry.score));
        lines.push("原因：" + String(entry.error || "未提供具体原因。"));
        return lines.join("\n");
      }).join("\n\n");
      diagnosticDetails.append(
        textNode("summary", "查看筛选与失败记录（" + diagnostics.length + "）"),
        textNode("pre", diagnosticText || "本次没有筛选跳过或失败记录。"),
      );
      article.append(diagnosticDetails);
      if (Array.isArray(run.items) && run.items.length) {
        const list = textNode("div", "", "run-items");
        run.items.forEach((video) => {
          const item = textNode("div", "", "run-item");
          item.append(textNode("span", "推荐分 " + String(video.score ?? "—") + " / 100", "run-item-score"));
          const url = safeHttpUrl(video.url);
          const title = textNode(url ? "a" : "span", String(video.title || video.bvid || "视频"));
          if (url) Object.assign(title, { href: url, target: "_blank", rel: "noopener noreferrer" });
          item.append(title);
          if (video.reason) item.append(textNode("p", String(video.reason)));
          if (video.source) item.append(textNode("p", "读取来源：" + sourceLabel(video)));
          list.append(item);
        });
        article.append(list);
      }
      const delivery = Array.isArray(run.delivery) ? run.delivery : [];
      if (delivery.length) {
        const block = textNode("div", "", "delivery-block");
        block.append(textNode("p", "投递记录", "delivery-heading"));
        delivery.forEach((part) => {
          const row = textNode("div", "", "delivery-row");
          let target = sessionLabel(part.target || "未知会话");
          if (Number(part.total) > 1) target += " · 第 " + (Number(part.part) + 1) + "/" + part.total + " 段";
          const label = textNode("div", "", "delivery-target");
          label.append(textNode("span", target));
          if (part.error) label.append(textNode("p", String(part.error), "delivery-error"));
          if (part.next_retry_at) label.append(textNode("p", "下次重试 " + formatTime(part.next_retry_at)));
          const badge = DELIVERY_STATUS[part.status] || [String(part.status || "待投递"), "neutral"];
          row.append(label, textNode("span", badge[0], "badge " + badge[1]));
          block.append(row);
        });
        article.append(block);
      }
      const uncertain = run.status === "uncertain" || delivery.some((part) => part.status === "uncertain");
      if (uncertain) article.append(textNode("p", "部分投递的结果尚未确认，请先到目标会话核对。确认没有送达后，再使用“已核对未送达，重试”；此操作会重发不确定片段，已确认成功的片段不会重复。", "run-warning"));
      const actions = textNode("div", "", "run-actions");
      actions.append(textNode("span", targets.length ? "投递目标：" + targets.map(sessionLabel).join("、") : "未指定投递目标", "run-target-summary"));
      if (typeof run.report === "string" && run.report.trim()) {
        const download = textNode("button", "下载 Markdown", "button secondary");
        download.type = "button";
        download.addEventListener("click", () => downloadReport(run));
        actions.append(download);
      }
      function action(label, actionName, unavailable = false, primary = false) {
        const button = textNode("button", busyRuns.has(String(run.id)) ? "处理中…" : label, "button " + (primary ? "primary" : "secondary"));
        button.type = "button";
        button.dataset.runAction = actionName;
        button.dataset.runId = String(run.id);
        button.dataset.unavailable = String(unavailable);
        if (label === "停止后续重试") button.dataset.stopRetries = "true";
        actions.append(button);
      }
      if (ACTIVE.has(run.status)) action("取消任务", "cancel");
      else if (run.status === "ready" && !uncertain) action(targets.length ? "立即投递至 " + targets.length + " 个会话 ↗" : "没有可投递的目标", "send", !targets.length, true);
      else {
        if (!uncertain && ["partial", "failed", "interrupted"].includes(run.status) && delivery.some((part) => ["failed", "retryable", "retry"].includes(part.status))) action("重试失败投递 ↗", "retry");
        if (["partial", "failed", "uncertain"].includes(run.status) && delivery.length) action("停止后续重试", "cancel");
        if (!delivery.length && ["failed", "interrupted", "cancelled"].includes(run.status) && state.subscriptions.some((plan) => plan.id === run.subscription_id)) action("重新生成预览", "regenerate");
      }
      if (uncertain && !ACTIVE.has(run.status)) action("已核对未送达，重试", "retry-uncertain");
      article.append(actions);
      $("digest-runs").append(article);
    });
    updateAvailability();
  }

  function schedule() {
    clearTimeout(timer);
    timer = null;
    if (!active || disposed || !canPoll()) return;
    const working = state.runs.some((run) => ACTIVE.has(run.status));
    timer = setTimeout(() => refresh(), working ? 2000 : 5000);
  }

  async function refresh(manual = false) {
    if (!active || disposed || !canPoll() || loading) return;
    clearTimeout(timer);
    loading = true;
    try {
      const response = await apiGet("digests");
      if (disposed) return;
      state = { ...state, ...response };
      state.subscriptions = Array.isArray(state.subscriptions) ? state.subscriptions : [];
      state.runs = Array.isArray(state.runs) ? state.runs : [];
      state.sessions = Array.isArray(state.sessions) ? state.sessions : [];
      renderSubscriptions();
      if (!editorInitialized) loadEditor(state.subscriptions[0] || {});
      else {
        renderTargets();
        if (!dirty && selectedId) {
          const selected = state.subscriptions.find((plan) => plan.id === selectedId);
          if (selected) loadEditor(selected);
          else loadEditor();
        }
      }
      renderRuns();
      updateAvailability();
      loaded = true;
      if (manual) showFeedback("订阅与日报状态已刷新。");
    } catch (error) {
      showFeedback("无法读取日报状态：" + errorText(error), true);
    } finally { loading = false; schedule(); }
  }

  const headings = {
    reader: [$("page-eyebrow").textContent, $("page-heading").textContent, $("page-description").textContent],
    library: ["READING LIBRARY", "阅读资料库", "搜索字幕、整理章节，或比较两条视频。"],
    explore: ["DISCOVERY & MEMORY", "探索与记忆", "追踪 UP 主新投稿，按群兴趣推荐，找回以前看过的片段。"],
    digests: ["YOUR DAILY READING", "搜索与日报", "按关键词搜索视频，预览推荐，或按指定日期自动投递。"],
    usage: ["USAGE & STATUS", "用量与运行状态", "查看各项能力消耗的模型用量和媒体资源。"],
  };
  const tabs = Object.keys(headings).filter((name) => $(name + "-tab"));
  function setTab(next) {
    active = next === "digests";
    tabs.forEach((name) => {
      const tab = $(name + "-tab");
      const selected = name === next;
      $(tab.getAttribute("aria-controls")).hidden = !selected;
      tab.classList.toggle("active", selected);
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    });
    [$("page-eyebrow").textContent, $("page-heading").textContent, $("page-description").textContent] = headings[next];
    document.querySelector(".reading-flow").hidden = next !== "reader";
    clearTimeout(timer);
    if (active) { updateAvailability(); refresh(); }
    else if (next === "reader") onOpenReader();
    document.dispatchEvent(new CustomEvent("bili-tab", { detail: next }));
  }

  tabs.forEach((name) => $(name + "-tab").addEventListener("click", () => setTab(name)));
  document.querySelector(".view-tabs").addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const index = tabs.findIndex((name) => $(name + "-tab").getAttribute("aria-selected") === "true");
    const offset = event.key === "ArrowLeft" ? -1 : 1;
    const next = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs.at(-1) : tabs[(index + offset + tabs.length) % tabs.length];
    setTab(next);
    $(next + "-tab").focus();
  });
  $("subscription-form").addEventListener("input", () => { dirty = true; updateAvailability(); });
  $("subscription-form").addEventListener("change", () => { dirty = true; updateAvailability(); });
  $("subscriptions-list").addEventListener("click", (event) => {
    const card = event.target.closest("[data-select-plan]");
    if (card && isUsable()) selectPlan(card.dataset.selectPlan);
  });
  $("new-subscription").addEventListener("click", () => selectPlan(""));
  $("refresh-digests").addEventListener("click", () => refresh(true));
  $("load-older-reports").addEventListener("click", () => { visibleRunLimit += 10; renderRuns(true); });

  $("subscription-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!isUsable() || saving) return;
    let plan;
    try { plan = collectPlan(); } catch (error) { showFeedback(errorText(error), true); return; }
    saving = true;
    updateAvailability();
    try {
      const response = await apiPost("subscriptions/save", { subscription: plan });
      if (!response.subscription?.id) throw new Error("保存接口未返回有效的订阅。");
      state.subscriptions = [response.subscription, ...state.subscriptions.filter((item) => item.id !== response.subscription.id)];
      loadEditor(response.subscription);
      showFeedback(plan.enabled ? "订阅已保存并启用，将按所选时间自动生成并投递到指定会话。" : "订阅已保存，自动运行保持关闭。可先生成预览。");
      await refresh();
    } catch (error) { showFeedback("保存订阅失败：" + errorText(error), true); }
    finally { saving = false; updateAvailability(); }
  });

  async function previewPlan(id) {
    const response = await apiPost("subscriptions/run", { id, preview: true });
    if (response.run) {
      state.runs = [response.run, ...state.runs.filter((item) => item.id !== response.run.id)];
      renderRuns();
    }
    showFeedback("预览任务已创建。此操作只生成日报，不会发送到会话。");
    await refresh();
    schedule();
  }

  $("subscription-preview").addEventListener("click", async () => {
    if (!isUsable() || !selectedId || dirty || previewing) return;
    previewing = true;
    updateAvailability();
    try { await previewPlan(selectedId); }
    catch (error) { showFeedback("创建预览失败：" + errorText(error), true); }
    finally { previewing = false; updateAvailability(); }
  });

  $("subscription-delete").addEventListener("click", async () => {
    if (!isUsable() || !selectedId || deleting) return;
    deleting = true;
    updateAvailability();
    try {
      const response = await apiPost("subscriptions/delete", { id: selectedId });
      if (response.ok === false) throw new Error("订阅未删除，请刷新后重试。");
      state.subscriptions = state.subscriptions.filter((item) => item.id !== selectedId);
      loadEditor(state.subscriptions[0] || {});
      showFeedback("订阅已删除，该计划不会继续自动运行。");
      await refresh();
    } catch (error) { showFeedback("删除订阅失败：" + errorText(error), true); }
    finally { deleting = false; updateAvailability(); }
  });

  $("digest-runs").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-run-action]");
    if (!button || !isUsable() || button.dataset.unavailable === "true") return;
    const id = button.dataset.runId;
    if (busyRuns.has(id)) return;
    const run = state.runs.find((item) => String(item.id) === id);
    if (!run) return;
    const action = button.dataset.runAction;
    const stopRetries = button.dataset.stopRetries === "true";
    busyRuns.add(id);
    updateAvailability();
    try {
      if (action === "regenerate") await previewPlan(run.subscription_id);
      else {
        const response = await apiPost("reports/" + (action === "retry-uncertain" ? "retry" : action), action === "retry-uncertain" ? { id, retry_uncertain: true } : { id });
        if (response.ok === false) throw new Error("当前任务已结束或无法执行此操作，请刷新状态。");
        if (response.run) state.runs = [response.run, ...state.runs.filter((item) => item.id !== response.run.id)];
        showFeedback(action === "send" ? "已请求投递到这份日报记录的目标会话，请查看下方逐项投递状态。"
          : action === "retry-uncertain" ? "已请求重试你确认未送达的不确定片段，已确认成功的片段不会重复。"
            : action === "retry" ? "已请求重试已知失败的投递，成功和待核对的消息不会重发。"
            : stopRetries ? "已请求停止后续重试，已经发出的消息不会撤回。" : "已请求取消任务。已经发出的消息无法撤回。");
        await refresh();
      }
    } catch (error) { showFeedback("日报操作失败：" + errorText(error), true); }
    finally { busyRuns.delete(id); renderRuns(true); schedule(); }
  });

  function renderSearch(videos, keyword, days) {
    $("search-results").hidden = false;
    $("search-result-count").textContent = "“" + keyword + "” · 最近 " + days + " 天 · " + videos.length + " 条结果";
    $("search-result-list").replaceChildren();
    if (!videos.length) {
      $("search-result-list").append(textNode("p", "没有找到符合条件的视频，可调整关键词或扩大时间范围。", "field-hint"));
      return;
    }
    videos.forEach((video, index) => {
      const row = textNode("article", "", "search-result");
      row.append(textNode("span", String(index + 1).padStart(2, "0"), "search-result-number"));
      const content = textNode("div", "", "search-result-content");
      const url = safeHttpUrl(video.url);
      const title = textNode(url ? "a" : "span", String(video.title || video.bvid || "视频"), "search-result-title");
      if (url) Object.assign(title, { href: url, target: "_blank", rel: "noopener noreferrer" });
      content.append(title);
      const meta = textNode("div", "", "video-meta");
      if (video.author) meta.append(textNode("span", String(video.author)));
      if (video.published_at) meta.append(textNode("span", formatTime(video.published_at)));
      if (video.duration) {
        const seconds = Math.max(0, Math.round(Number(video.duration) || 0));
        meta.append(textNode("span", Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0")));
      }
      content.append(meta);
      if (video.description) content.append(textNode("p", String(video.description).slice(0, 250), "search-description"));
      row.append(content);
      const read = textNode("button", "试读 ↗", "text-link");
      read.type = "button";
      read.dataset.searchRead = String(video.url || video.bvid || "");
      read.disabled = !read.dataset.searchRead;
      row.append(read);
      $("search-result-list").append(row);
    });
    const create = textNode("button", "用这个关键词新建订阅 ↗", "text-link new-plan-hint");
    create.type = "button";
    create.setAttribute("data-digest-control", "");
    create.addEventListener("click", () => selectPlan("", keyword));
    $("search-result-list").append(create);
  }

  $("search-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!isUsable() || searching) return;
    const keyword = $("search-keyword").value.trim();
    const days = Number($("search-days").value);
    const limit = Number($("search-limit").value);
    if (!keyword || keyword.length > 80 || !Number.isInteger(days) || days < 1 || days > 30 || !Number.isInteger(limit) || limit < 1 || limit > 30) {
      showFeedback("请填写 80 字以内的关键词，并将搜索天数和数量设为 1–30 之间的整数。", true);
      return;
    }
    searching = true;
    updateAvailability();
    try {
      const response = await apiPost("search", { keyword, lookback_days: days, limit, order: "pubdate" });
      renderSearch(Array.isArray(response.videos) ? response.videos : [], keyword, days);
    } catch (error) { showFeedback("搜索失败：" + errorText(error), true); }
    finally { searching = false; updateAvailability(); }
  });

  $("search-result-list").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-search-read]");
    if (!button || !isUsable()) return;
    const url = button.dataset.searchRead;
    if (!url || busyVideos.has(url)) return;
    busyVideos.add(url);
    updateAvailability();
    try {
      await apiPost("analyze", { url, umo: "" });
      setTab("reader");
      showFeedback("试读任务已创建，请在“视频阅读”的最近任务中查看。此次试读不会发送到会话。");
    } catch (error) { showFeedback("创建试读失败：" + errorText(error), true); }
    finally { busyVideos.delete(url); updateAvailability(); }
  });

  document.addEventListener("visibilitychange", () => { clearTimeout(timer); if (!document.hidden && active) refresh(); });
  window.addEventListener("pagehide", () => { disposed = true; clearTimeout(timer); });
  window.addEventListener("pageshow", (event) => { if (event.persisted) { disposed = false; if (active) refresh(); } });
  loadEditor();
  editorInitialized = false;
  return {
    updateAvailability,
    refresh,
    setContext(context) {
      if (Array.isArray(context.sessions)) { state.sessions = context.sessions; renderTargets(); }
      updateAvailability();
      if (active && !loaded && !loading) refresh();
    },
  };
}

export function createDigestDemo(sessions) {
  const firstId = "1".repeat(32);
  const secondId = "2".repeat(32);
  const target = sessions[0]?.umo || "demo:group:123456789";
  const demoVideos = [
    { bvid: "BV1xx411c7mD", title: "开源模型的一次小型实践：从想法到可用工具", author: "示例 · 开源观察", published_at: 1792800000, duration: 785, url: "https://www.bilibili.com/video/BV1xx411c7mD", description: "【演示搜索结果】从需求出发，展示一个小型应用的实现过程。" },
    { bvid: "BV1xx411c7mE", title: "用一个小实验，理解注意力机制", author: "示例 · 科学手记", published_at: 1792713600, duration: 632, url: "https://www.bilibili.com/video/BV1xx411c7mE", description: "【演示搜索结果】用可复现的小实验，解释模型中的上下文与注意力。" },
    { bvid: "BV1xx411c7mF", title: "本周值得关注的三个开源项目", author: "示例 · 代码周刊", published_at: 1792627200, duration: 1080, url: "https://www.bilibili.com/video/BV1xx411c7mF", description: "【演示搜索结果】关注可运行的项目与明确的使用边界。" },
  ];
  const report = "【演示日报 · 仅为界面示例】\n\n今日选读\n1. 开源模型的一次小型实践\n值得看：给出了具体的实现过程和使用边界。\n读取来源：B 站字幕。\n\n2. 用一个小实验，理解注意力机制\n值得看：可以用实验验证核心概念。\n读取来源：B 站字幕。\n\n这份演示内容不会发送到真实会话。";
  const items = demoVideos.slice(0, 2).map((video, index) => ({ ...video, score: 88 - index * 5, reason: index ? "实验清楚，适合建立直觉。" : "有实际操作和方法，信息密度较高。", source: "B 站字幕" }));
  const state = {
    subscriptions: [
      { ...PLAN_DEFAULTS, id: firstId, name: "每天的 AI 阅读", enabled: false, keywords: ["开源大模型", "AI 应用"], targets: [target] },
      { ...PLAN_DEFAULTS, id: secondId, name: "科学与日常", enabled: true, weekdays: [2, 4, 6], keywords: ["科学实验", "科普"], targets: [target], time: "20:30" },
    ],
    runs: [
      { id: "a".repeat(32), subscription_id: firstId, name: "每天的 AI 阅读", status: "ready", stage: "预览已完成", progress: 100, report, items, targets: [target], preview: true, delivery: [], created_at: "2026-10-25T09:00:00+08:00" },
      { id: "b".repeat(32), subscription_id: secondId, name: "科学与日常", status: "partial", stage: "部分投递失败", progress: 100, report, items: items.slice(0, 1), targets: [target], preview: false, delivery: [{ target, part: 0, total: 1, status: "failed", error: "【演示错误】消息平台暂时不可用。", attempts: 1 }], created_at: "2026-10-24T20:30:00+08:00" },
      { id: "c".repeat(32), subscription_id: firstId, name: "每天的 AI 阅读 · 处理中示例", status: "building", stage: "读取候选视频字幕", progress: 35, report: "", items: [], targets: [target], preview: true, delivery: [], created_at: "2026-10-24T09:00:00+08:00" },
      { id: "d".repeat(32), subscription_id: secondId, name: "人工核对 · 演示", status: "cancelled", stage: "已取消", progress: 95, report, items: [], targets: [target], preview: false, delivery: [{ target, part: 0, total: 1, status: "uncertain", error: "【演示状态】发送结果未知，请先到目标会话核对。", attempts: 1 }], created_at: "2026-10-23T20:30:00+08:00" },
    ],
    sessions, timezones: ["Asia/Shanghai", "Asia/Tokyo", "Asia/Singapore", "UTC", "Europe/London", "America/New_York"],
  };
  state.runs[0].target_counts = { [target]: items.length };
  state.runs[0].diagnostics = [{ kind: "skip", stage: "内容筛选", keyword: "开源大模型", bvid: "BV1xx411c7mF", score: 45, error: "【演示跳过】内容与当前阅读偏好相关性较低。" }];
  state.runs[1].diagnostics = [{ kind: "error", stage: "字幕读取", keyword: "科学实验", bvid: "BV1xx411c7mF", error: "【演示错误】未获取到可用字幕，本轮跳过。" }];
  const copy = (value) => JSON.parse(JSON.stringify(value));
  return {
    get(endpoint) { return endpoint === "digests" ? copy(state) : undefined; },
    post(endpoint, body) {
      if (endpoint === "search") return { videos: copy(demoVideos.slice(0, body.limit)) };
      if (endpoint === "subscriptions/save") {
        const plan = { ...copy(body.subscription), id: body.subscription.id || Date.now().toString(16).padStart(32, "0") };
        state.subscriptions = [plan, ...state.subscriptions.filter((item) => item.id !== plan.id)];
        return { subscription: copy(plan) };
      }
      if (endpoint === "subscriptions/delete") { state.subscriptions = state.subscriptions.filter((item) => item.id !== body.id); return { ok: true }; }
      if (endpoint === "subscriptions/run") {
        const plan = state.subscriptions.find((item) => item.id === body.id);
        if (!plan) throw new Error("演示订阅不存在。");
        const run = { id: Date.now().toString(16).padStart(32, "0"), subscription_id: plan.id, name: plan.name, status: "ready", stage: "预览已完成", progress: 100, report, items: copy(items), targets: [...plan.targets], preview: true, delivery: [], created_at: new Date().toISOString() };
        run.report_format = plan.report_format;
        run.items = run.items.slice(0, plan.max_items);
        if (plan.allow_visual && run.items.length > 1) {
          Object.assign(run.items[1], {
            source: "visual_sample", sample_times: ["00:26", "01:40", "03:12"], complete: false,
            reason: "采样帧展示了用不同颜色标注实验步骤的示意图。",
            description: "可见手绘的注意力分布图和对比表格。",
          });
        }
        run.report = "【演示日报】" + plan.name + "\n\n" + run.items.map((video, index) => [
          (index + 1) + ". " + video.title + " · " + video.author, video.url,
          ...(plan.report_format === "brief" ? [] : ["评分：" + video.score + "/100", "内容：" + video.description]),
          "推荐：" + video.reason, "依据：" + sourceLabel(video),
        ].join("\n")).join("\n\n");
        run.target_counts = Object.fromEntries(run.targets.map((target) => [target, run.items.length]));
        state.runs.unshift(run);
        return { run: copy(run) };
      }
      if (["reports/send", "reports/retry", "reports/cancel"].includes(endpoint)) {
        const run = state.runs.find((item) => item.id === body.id);
        if (!run) throw new Error("演示日报不存在。");
        if (endpoint === "reports/cancel") { run.status = "cancelled"; return { ok: true }; }
        if (endpoint === "reports/retry" && run.delivery.some((part) => part.status === "uncertain") && body.retry_uncertain !== true) throw new Error("请先确认不确定的投递未送达。");
        run.status = "completed";
        run.preview = false;
        run.delivery = run.targets.map((destination) => ({ target: destination, part: 0, total: 1, status: "delivered", attempts: 1 }));
        return { run: copy(run) };
      }
      return undefined;
    },
  };
}
