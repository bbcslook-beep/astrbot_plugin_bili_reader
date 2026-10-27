import { createDigestWorkspace, createDigestDemo } from "./digests.js";

const $ = (id) => document.getElementById(id);
const DEFAULTS = {
  enabled: true, group_ids: [], private_enabled: true, trigger_mode: "auto",
  chat_provider_id: "", stt_provider_id: "", asr_enabled: true,
  max_video_minutes: 60, max_audio_mb: 100, chunk_seconds: 180, cache_hours: 168,
  context_minutes: 120, max_queue: 12, reply_chars: 1800, chunk_chars: 7000,
  request_timeout: 45,
  visual_enabled: true, visual_auto_enabled: true, visual_mode: "direct", visual_source: "video", vision_provider_id: "",
  visual_frames_per_minute: 4, visual_max_frames: 24, visual_frame_width: 1920, visual_max_video_mb: 128,
};
const NUMBER_FIELDS = {
  max_video_minutes: [1, 240], max_audio_mb: [10, 300], chunk_seconds: [30, 600],
  cache_hours: [1, 720], context_minutes: [1, 1440], max_queue: [1, 50],
  reply_chars: [300, 5000], chunk_chars: [2000, 12000], request_timeout: [10, 180],
  visual_frames_per_minute: [1, 12], visual_max_frames: [1, 64], visual_frame_width: [320, 1920], visual_max_video_mb: [16, 512],
};
const STATUS = {
  queued: ["等待中", "neutral"], running: ["解析中", "success"],
  completed: ["已完成", "success"], failed: ["失败", "danger"],
  cancelled: ["已取消", "neutral"], canceled: ["已取消", "neutral"],
};
const STAGES = {
  queued: "等待开始", resolving: "识别视频", metadata: "读取视频信息",
  fetching: "读取视频内容", subtitle: "读取字幕", subtitles: "读取字幕",
  downloading: "下载音频", audio: "提取音频", transcoding: "处理音频",
  transcribing: "语音识别", asr: "语音识别", summarizing: "理解与总结",
  analyzing: "理解视频", delivering: "发送结果", completed: "解析完成",
  done: "解析完成", failed: "解析失败", cancelled: "任务已取消",
};

let bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const demoMode = !bridge && new URLSearchParams(location.search).get("demo") === "1";
let usable = false;
let disposed = false;
let initialized = false;
let dirty = false;
let saving = false;
let checking = false;
let startingLogin = false;
let loggingOut = false;
let submitting = false;
let testingVisual = false;
let statusInFlight = false;
let loginInFlight = false;
let statusTimer = null;
let loginTimer = null;
let loginKey = "";
let loginExpiresAt = 0;
let loginGeneration = 0;
let lastStatus = { settings: DEFAULTS, account: {}, providers: { chat: [], stt: [] }, sessions: [], tasks: [] };
let taskSignature = "";
const taskActions = new Set();
let digestUI = null;

function textNode(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function showFeedback(message, error = false) {
  $("feedback-text").textContent = message;
  $("feedback").classList.toggle("error", error);
  $("feedback").hidden = false;
}

function errorText(error) {
  return String(error?.message || error || "请求失败，请稍后重试。").slice(0, 1200);
}

function unwrap(value) {
  if (value?.status === "error") throw new Error(value.message || "操作失败。");
  if (value?.status === "ok" && Object.hasOwn(value, "data")) return value.data;
  return value;
}

async function apiGet(endpoint, params) {
  if (!usable || disposed) throw new Error("请从 AstrBot 插件视图打开。");
  return unwrap(await bridge.apiGet(endpoint, params));
}

async function apiPost(endpoint, body = {}) {
  if (!usable || disposed) throw new Error("请从 AstrBot 插件视图打开。");
  return unwrap(await bridge.apiPost(endpoint, body));
}

function updateControls() {
  document.querySelectorAll("[data-action], [data-setting]").forEach((control) => {
    control.disabled = !usable || (saving && control.hasAttribute("data-setting"));
  });
  $("save-settings").disabled = !usable || !dirty || saving;
  $("save-settings").textContent = saving ? "保存中…" : "保存设置 ↗";
  $("save-state").textContent = !usable ? "等待连接 AstrBot" : saving ? "正在保存…" : dirty ? "有尚未保存的修改" : "设置已同步";
  $("save-state").classList.toggle("dirty", dirty && !saving);
  $("login-start").disabled = !usable || startingLogin || loggingOut;
  $("login-start").textContent = startingLogin ? "正在生成二维码…" : loginKey ? "刷新二维码 ↗" : lastStatus.account?.logged_in ? "更换账号 ↗" : "扫码登录 ↗";
  $("account-check").disabled = !usable || checking || loggingOut;
  $("account-check").textContent = checking ? "检查中…" : "检查登录";
  $("login-logout").disabled = !usable || loggingOut;
  $("login-logout").textContent = loggingOut ? "退出中…" : "退出账号";
  $("analyze-button").disabled = !usable || submitting;
  $("analyze-button").textContent = submitting ? "正在创建任务…" : "开始解析 →";
  $("visual-test-button").disabled = !usable || testingVisual || !lastStatus.settings?.visual_enabled;
  $("visual-test-button").textContent = testingVisual ? "正在抽帧并识别…" : "测试看画面 / OCR →";
  document.querySelectorAll("[data-task-action]").forEach((button) => {
    button.disabled = !usable || taskActions.has(button.dataset.taskId);
  });
  updateSttHint();
  updateVisualHint();
  digestUI?.updateAvailability();
}

function optionsFor(select, providers, value, emptyLabel) {
  const selected = value ?? select.value ?? "";
  const items = Array.isArray(providers) ? providers : [];
  const signature = JSON.stringify([items, selected, emptyLabel]);
  if (select.dataset.optionsSignature === signature) return;
  select.replaceChildren(new Option(emptyLabel, ""));
  items.forEach((provider) => {
    const id = String(provider.id ?? "");
    if (id) select.add(new Option(String(provider.name || id), id));
  });
  if (selected && !Array.from(select.options).some((item) => item.value === selected)) {
    select.add(new Option(selected + "（当前不可用）", selected));
  }
  select.value = selected;
  select.dataset.optionsSignature = signature;
}

function applySettings(settings) {
  const values = { ...DEFAULTS, ...settings };
  Object.keys(DEFAULTS).forEach((key) => {
    const control = $(key);
    if (!control) return;
    if (control.type === "checkbox") control.checked = Boolean(values[key]);
    else if (key === "group_ids") control.value = Array.isArray(values[key]) ? values[key].join("\n") : "";
    else if (!key.endsWith("_provider_id")) control.value = values[key];
  });
  optionsFor($("chat_provider_id"), lastStatus.providers?.chat, values.chat_provider_id, "跟随当前会话");
  optionsFor($("stt_provider_id"), lastStatus.providers?.stt, values.stt_provider_id, "跟随当前会话");
  optionsFor($("vision_provider_id"), lastStatus.providers?.chat, values.vision_provider_id, "跟随当前会话");
}

function collectSettings() {
  const settings = {};
  Object.keys(DEFAULTS).forEach((key) => {
    const control = $(key);
    if (control.type === "checkbox") settings[key] = control.checked;
    else if (key === "group_ids") {
      const ids = control.value.split(/[\s,，;；]+/).map((item) => item.trim()).filter(Boolean);
      settings[key] = [...new Set(ids)];
      if (settings[key].length > 200 || settings[key].some((id) => !/^\d{1,20}$/.test(id))) {
        control.focus();
        throw new Error("请填写有效的数字群号，最多 200 个；每行一个或用逗号分隔。");
      }
    } else if (NUMBER_FIELDS[key]) {
      const value = Number(control.value);
      const [minimum, maximum] = NUMBER_FIELDS[key];
      if (!control.value.trim() || !Number.isInteger(value) || value < minimum || value > maximum) {
        control.closest("details")?.setAttribute("open", "");
        control.focus();
        const label = document.querySelector('label[for="' + key + '"]')?.textContent || key;
        throw new Error(label + "：请输入 " + minimum + "–" + maximum + " 之间的整数。");
      }
      settings[key] = value;
    } else settings[key] = control.value;
  });
  return settings;
}

function updateSttHint() {
  const enabled = $("asr_enabled").checked;
  const providers = lastStatus.providers?.stt || [];
  $("stt-fields").hidden = !enabled;
  if (!enabled) return;
  if (!usable) {
    $("stt-hint").classList.remove("warning");
    $("stt-hint").textContent = "连接 AstrBot 后，将显示已配置的语音识别服务。";
    return;
  }
  const missing = !providers.length;
  $("stt-hint").classList.toggle("warning", missing);
  $("stt-hint").textContent = missing
    ? "尚未发现可用的 STT 服务。字幕解析正常；无字幕视频将无法转写。可先在 AstrBot 中配置语音识别服务。"
    : $("stt_provider_id").value
      ? "无字幕时使用所选服务转写。云端服务可能按用量计费。"
      : "无字幕时跟随当前会话的 STT 服务；若会话未配置则无法转写。字幕解析不受影响。";
}

function updateVisualHint() {
  const enabled = $("visual_enabled").checked;
  const automatic = $("visual_auto_enabled").checked;
  const describe = $("visual_mode").value === "describe";
  const economy = $("visual_source").value === "storyboard";
  $("visual-quality-hint").textContent = economy
    ? "省流量模式优先使用 B 站故事板预览，常见单帧只有480×270等缩略图尺寸；它不是480p视频，小字可能无法辨认。"
    : "优先下载视频轨道并由 FFmpeg 解码真实画面，尽量保留源视频细节。未安装 FFmpeg、下载失败或超限时会降级到故事板预览，并显示原因及实际尺寸。";
  $("visual-fields").hidden = !enabled;
  $("vision-provider-field").hidden = !describe;
  const density = Number($("visual_frames_per_minute").value);
  const maximum = Number($("visual_max_frames").value);
  if (Number.isInteger(density) && density >= 1 && density <= 12 && Number.isInteger(maximum) && maximum >= 1 && maximum <= 64) {
    const targets = [30, 60, 180, 600].map((seconds) => Math.min(maximum, Math.max(1, Math.ceil(seconds / 60 * density))));
    $("visual-sampling-hint").textContent = "按当前设置：30秒目标" + targets[0] + "帧，1分钟" + targets[1] + "帧，3分钟" + targets[2] + "帧，10分钟" + targets[3] + "帧。目标密度 " + density + " 帧/分钟，单次最多 " + maximum + " 帧；实际数量受可用画面限制。";
  } else $("visual-sampling-hint").textContent = "填写有效的目标密度与单次总上限后，可查看不同视频时长对应的采样目标。";
  if (!enabled) return;
  const hint = $("visual-hint");
  const missing = usable && describe && !lastStatus.providers?.chat?.length;
  hint.classList.toggle("warning", missing);
  const triggerHint = automatic
    ? "讨论视频内容时会结合已有资料判断是否需要补看画面，无需固定的抽帧指令。"
    : "自动判断已关闭，只有明确要求看画面时才抽帧。";
  hint.textContent = !usable
    ? "连接 AstrBot 后，可选择已配置的多模态模型。"
    : missing
      ? "尚未发现可用的聊天模型。请先在 AstrBot 配置支持图片输入的模型。"
      : describe
        ? "图片转述模型负责画面文字识别与描述，聊天模型只接收文字资料。选中的转述模型须支持图片输入。" + triggerHint
        : "抽到的画面直接提供给本轮聊天模型，须使用支持图片输入的多模态模型。" + triggerHint;
}

function visualTimestamp(value) {
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds < 0) return "未知时间";
  const whole = Math.floor(seconds);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const secs = whole % 60;
  return (hours ? String(hours).padStart(2, "0") + ":" : "") + String(minutes).padStart(2, "0") + ":" + String(secs).padStart(2, "0");
}

function renderVisualResult(result) {
  const frames = Array.isArray(result?.frames) ? result.frames.slice(0, 64) : [];
  const fragment = document.createDocumentFragment();
  let count = 0;
  frames.forEach((frame) => {
    const source = frame?.image_url;
    if (typeof source !== "string" || source.length > 4 * 1024 * 1024 || !/^data:image\/(?:jpeg|png|webp);base64,[a-z0-9+/=\s]+$/i.test(source)) return;
    const figure = textNode("figure", "", "visual-frame");
    const image = document.createElement("img");
    image.src = source;
    image.alt = "视频采样画面 " + visualTimestamp(frame.timestamp);
    image.loading = "lazy";
    const dimensions = Number.isInteger(frame.width) && frame.width > 0 && Number.isInteger(frame.height) && frame.height > 0
      ? " · " + frame.width + "×" + frame.height + " 像素" : "";
    const origin = frame.source === "video" ? "视频解码" : frame.source === "storyboard" ? "故事板预览" : "采样画面";
    const caption = textNode("figcaption", "采样时间 " + visualTimestamp(frame.timestamp) + " · " + origin + dimensions);
    const download = textNode("a", "下载抽帧原图", "text-link visual-download");
    download.href = source;
    download.download = "bili-frame-" + String(count + 1) + "-" + String(frame.timestamp || 0).replace(/[^0-9.]/g, "") + (source.startsWith("data:image/png;") ? ".png" : source.startsWith("data:image/webp;") ? ".webp" : ".jpg");
    caption.append(download);
    figure.append(image, caption);
    fragment.append(figure);
    count += 1;
  });
  if (!count) throw new Error("没有收到可显示的采样画面，请检查视频与抽帧环境。");
  $("visual-frame-list").replaceChildren(fragment);
  const density = Number(result.sampling?.requested_density);
  const samplingNote = result.sampling?.mode === "timestamps"
    ? "指定时刻采样，本次实际显示 " + count + " 帧；概览密度只用于整段或区间采样。"
    : Number.isFinite(density) && density > 0
      ? "目标 " + density + " 帧/分钟，本次实际显示 " + count + " 帧；" + (result.sampling?.payload_limited ? "已达到图片总大小限制。" : result.sampling?.limit_applied ? "已达到单次总上限，有效密度会降低。" : "仅覆盖实际采样时刻。")
      : "本次实际显示 " + count + " 帧；受单次总上限和可用画面限制。";
  $("visual-result-note").textContent = (samplingNote + "\n" + String(result.note || "仅代表所示时刻，不代表看完整片。")).slice(0, 3000);
  const description = typeof result.description === "string" ? result.description.slice(0, 30000) : "";
  $("visual-description").textContent = description;
  $("visual-description").hidden = !description;
  $("visual-result").hidden = false;
}

function renderAccount(account = {}) {
  const loggedIn = account.logged_in === true;
  const stored = account.has_credential === true;
  const accountMessages = {
    unchecked: "已保存凭证，点击检查登录以验证账号。",
    unknown: "暂时无法确认账号状态，可稍后再检查。",
    expired: "登录凭证已失效，请重新扫码登录。",
    invalid_credential: "本地登录凭证无效，请重新扫码登录。",
    risk_control: "B 站暂时限制了账号检查，请稍后再试。",
  };
  $("account-badge").className = "badge " + (loggedIn ? "success" : stored ? "warning" : "neutral");
  $("account-badge").textContent = loggedIn ? "已登录" : ["expired", "invalid_credential"].includes(account.status) ? "需重新登录" : stored ? "待验证" : "未登录";
  $("account-name").textContent = loggedIn ? String(account.username || "B 站账号") : stored ? "已保存登录凭证" : "尚未登录";
  $("account-detail").textContent = loggedIn
    ? (account.uid ? "UID " + account.uid + " · 凭证已保存在本地" : "凭证已保存在本地")
    : String(account.message || account.error || accountMessages[account.status] || (stored ? "点击检查登录，确认凭证是否有效。" : "扫码后，将凭证保存在插件本地。"));
  $("login-logout").hidden = !stored && !loggedIn;
}

function safeHttpUrl(value) {
  try {
    const url = new URL(String(value));
    return ["https:", "http:"].includes(url.protocol) ? url.href : "";
  } catch { return ""; }
}

function qrImageSource(value) {
  if (typeof value !== "string") return "";
  if (/^data:image\/(png|jpe?g|webp);base64,[a-z0-9+/=\s]+$/i.test(value)) return value;
  if (/^[a-z0-9+/=\s]{80,}$/i.test(value)) return "data:image/png;base64," + value.replace(/\s/g, "");
  return safeHttpUrl(value);
}

function taskResultText(result) {
  if (result == null) return "";
  if (typeof result === "string") return result;
  if (typeof result === "object") {
    const known = result.summary || result.text || result.content || result.markdown;
    if (typeof known === "string") return known;
  }
  return JSON.stringify(result, null, 2);
}

function formatTime(raw) {
  if (!raw) return "";
  const date = new Date(typeof raw === "number" ? raw * (raw < 1e12 ? 1000 : 1) : raw);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
}

function renderTasks(tasks, force = false) {
  const items = (Array.isArray(tasks) ? tasks : []).slice(0, 10);
  const signature = JSON.stringify(items);
  if (!force && signature === taskSignature) return;
  const openResults = new Set(Array.from(document.querySelectorAll(".task-result[open]")).map((node) => node.dataset.taskId));
  taskSignature = signature;
  $("task-count").textContent = String(items.length);
  $("task-list").replaceChildren();
  if (!items.length) {
    const empty = textNode("div", "", "empty-state");
    empty.append(textNode("span", "↗"), textNode("p", "还没有解析任务"), textNode("small", "分享视频到已启用的群，或在上方粘贴链接。"));
    $("task-list").append(empty);
    return;
  }
  items.forEach((task) => {
    const status = String(task.status || "queued");
    const [label, tone] = STATUS[status] || [status, "neutral"];
    const item = textNode("article", "", "task-item");
    const top = textNode("div", "", "task-topline");
    top.append(textNode("span", label, "badge " + tone), textNode("time", formatTime(task.updated_at || task.created_at)));
    item.append(top, textNode("h3", String(task.title || task.url || "正在识别视频…"), "task-title"));
    if (!task.publish_result) item.append(textNode("p", "后台阅读 · 不主动发送解析结果", "field-hint"));
    const url = safeHttpUrl(task.url);
    if (url) {
      const link = textNode("a", String(task.url), "task-link");
      Object.assign(link, { href: url, target: "_blank", rel: "noopener noreferrer" });
      item.append(link);
    }
    if (["queued", "running"].includes(status)) {
      const progress = Math.min(100, Math.max(0, Number(task.progress) || 0));
      const stage = textNode("div", "", "task-stage");
      stage.append(textNode("span", STAGES[task.stage] || String(task.stage || (status === "queued" ? "等待开始" : "正在处理"))), textNode("span", Math.round(progress) + "%"));
      const track = textNode("div", "", "progress-track");
      track.setAttribute("role", "progressbar");
      track.setAttribute("aria-label", "视频解析进度");
      track.setAttribute("aria-valuenow", String(progress));
      track.setAttribute("aria-valuemin", "0");
      track.setAttribute("aria-valuemax", "100");
      const fill = textNode("div", "", "progress-fill");
      fill.style.width = progress + "%";
      track.append(fill);
      item.append(stage, track);
    }
    if (status === "failed" && task.stage && !["处理失败", "failed"].includes(task.stage)) {
      item.append(textNode("p", "失败阶段：" + (STAGES[task.stage] || String(task.stage)), "field-hint"));
    }
    if (task.error) item.append(textNode("p", String(task.error), "task-error"));
    const result = taskResultText(task.result);
    if (result) {
      const details = textNode("details", "", "task-result");
      details.dataset.taskId = String(task.id);
      details.open = openResults.has(String(task.id));
      details.append(textNode("summary", task.publish_result ? "查看解析结果" : "查看内部阅读笔记"), textNode("pre", result));
      item.append(details);
    }
    if (["queued", "running", "failed", "cancelled", "canceled"].includes(status)) {
      const actions = textNode("div", "", "task-actions");
      const retry = !["queued", "running"].includes(status);
      const button = textNode("button", taskActions.has(String(task.id)) ? "处理中…" : retry ? "重新解析 ↗" : "取消任务", "text-link");
      button.type = "button";
      button.dataset.taskAction = retry ? "retry" : "cancel";
      button.dataset.taskId = String(task.id);
      button.disabled = !usable || taskActions.has(String(task.id));
      actions.append(button);
      item.append(actions);
    }
    $("task-list").append(item);
  });
}

function renderStatus(status, forceSettings = false) {
  lastStatus = { ...lastStatus, ...status };
  if (!initialized || forceSettings || !dirty) applySettings(lastStatus.settings);
  else {
    optionsFor($("chat_provider_id"), lastStatus.providers?.chat, $("chat_provider_id").value, "跟随当前会话");
    optionsFor($("stt_provider_id"), lastStatus.providers?.stt, $("stt_provider_id").value, "跟随当前会话");
    optionsFor($("vision_provider_id"), lastStatus.providers?.chat, $("vision_provider_id").value, "跟随当前会话");
  }
  initialized = true;
  renderAccount(lastStatus.account);
  optionsFor($("test-session"), (lastStatus.sessions || []).map((session) => ({ id: session.umo, name: session.label || session.umo })), $("test-session").value, "仅在此页面查看");
  $("ffmpeg-status").className = lastStatus.diagnostics?.ffmpeg ? "ok" : "warning";
  $("ffmpeg-status").textContent = lastStatus.diagnostics?.ffmpeg ? "FFmpeg 可用" : "FFmpeg 未发现 · 语音转写与高清抽帧受限";
  $("provider-count").textContent = (lastStatus.providers?.chat?.length || 0) + " 个聊天模型 · " + (lastStatus.providers?.stt?.length || 0) + " 个 STT 服务";
  $("version").textContent = lastStatus.version ? "v" + String(lastStatus.version).replace(/^v/, "") : "";
  renderTasks(lastStatus.tasks);
  updateControls();
  digestUI?.setContext(lastStatus);
}

function clearStatusTimer() { clearTimeout(statusTimer); statusTimer = null; }
function clearLoginTimer() { clearTimeout(loginTimer); loginTimer = null; }
function canPoll() { return usable && !disposed && !document.hidden; }

function scheduleStatus() {
  clearStatusTimer();
  if (!canPoll()) return;
  const active = (lastStatus.tasks || []).some((task) => ["queued", "running"].includes(task.status));
  statusTimer = setTimeout(() => refreshStatus(), active ? 2000 : 5000);
}

async function refreshStatus(manual = false) {
  if (!canPoll() || statusInFlight) return;
  clearStatusTimer();
  statusInFlight = true;
  try {
    const status = await apiGet("status");
    if (disposed) return;
    if (!status || typeof status !== "object") throw new Error("状态接口返回格式无效。");
    renderStatus(status);
    $("connection").textContent = demoMode ? "演示数据" : "已连接";
    $("connection").className = "connection connected";
    if (manual) showFeedback(demoMode ? "演示状态已刷新。" : "状态已刷新。");
  } catch (error) {
    $("connection").textContent = "连接异常";
    $("connection").className = "connection error";
    showFeedback("无法读取插件状态：" + errorText(error), true);
  } finally {
    statusInFlight = false;
    scheduleStatus();
  }
}

function stopLogin(hide = false) {
  loginGeneration += 1;
  loginKey = "";
  loginExpiresAt = 0;
  clearLoginTimer();
  if (hide) {
    $("qr-area").hidden = true;
    $("qr-image").removeAttribute("src");
    $("qr-link").hidden = true;
  }
  updateControls();
}

function scheduleLogin() {
  clearLoginTimer();
  if (canPoll() && loginKey) loginTimer = setTimeout(pollLogin, 3000);
}

async function pollLogin() {
  if (!canPoll() || !loginKey || loginInFlight) return;
  clearLoginTimer();
  if (loginExpiresAt && Date.now() >= loginExpiresAt) {
    $("qr-state").textContent = "二维码已过期，请刷新后再试";
    stopLogin();
    return;
  }
  loginInFlight = true;
  const generation = loginGeneration;
  const key = loginKey;
  try {
    const response = await apiPost("login/poll", { key });
    if (disposed || generation !== loginGeneration) return;
    const state = String(response.state || response.status || "waiting").toLowerCase();
    if (["ok", "success", "logged_in", "confirmed"].includes(state) || response.logged_in === true) {
      stopLogin(true);
      showFeedback("登录成功，凭证已保存到插件本地。");
      await refreshStatus();
    } else if (["expired", "timeout", "cancelled", "canceled"].includes(state)) {
      $("qr-state").textContent = "二维码已过期或取消，请刷新后再试";
      stopLogin();
    } else if (["scanned", "confirm", "pending_confirmation"].includes(state)) {
      $("qr-state").textContent = "已扫码，请在手机上确认登录";
    } else if (["error", "failed"].includes(state)) {
      throw new Error(response.message || "扫码登录失败，请刷新二维码。");
    } else $("qr-state").textContent = demoMode ? "演示二维码 · 不会登录真实账号" : "等待扫码";
  } catch (error) {
    if (generation === loginGeneration) {
      $("qr-state").textContent = "暂时无法检查登录状态，稍后重试";
      showFeedback("扫码状态检查失败：" + errorText(error), true);
    }
  } finally {
    loginInFlight = false;
    scheduleLogin();
  }
}

$("settings-form").addEventListener("input", () => { dirty = true; updateControls(); });
$("settings-form").addEventListener("change", () => { dirty = true; updateControls(); });
$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!usable || saving) return;
  let patch;
  try { patch = collectSettings(); } catch (error) { showFeedback(errorText(error), true); return; }
  saving = true;
  updateControls();
  try {
    const response = await apiPost("settings", patch);
    dirty = false;
    renderStatus({ settings: response.settings || patch }, true);
    showFeedback(demoMode ? "演示设置已更新，仅保存在当前页面。" : "设置已保存，将用于后续解析任务。");
  } catch (error) { showFeedback("保存失败：" + errorText(error), true); }
  finally { saving = false; updateControls(); }
});

$("login-start").addEventListener("click", async () => {
  if (!usable || startingLogin) return;
  stopLogin(true);
  startingLogin = true;
  updateControls();
  try {
    const response = await apiPost("login/start");
    const image = qrImageSource(response.qr_image);
    if (!response.key || !image) throw new Error("未收到有效的登录二维码，请重试。");
    loginKey = String(response.key);
    loginExpiresAt = Date.now() + (Number(response.expires_in) || 180) * 1000;
    $("qr-image").src = image;
    $("qr-area").hidden = false;
    $("qr-state").textContent = demoMode ? "演示二维码 · 不会登录真实账号" : "等待扫码";
    $("qr-help").textContent = demoMode ? "此图仅用于界面演示，请勿扫码。" : "使用哔哩哔哩手机客户端扫码，并确认登录。";
    const url = safeHttpUrl(response.url);
    $("qr-link").hidden = !url || demoMode;
    if (url) $("qr-link").href = url;
    scheduleLogin();
  } catch (error) { showFeedback("生成二维码失败：" + errorText(error), true); }
  finally { startingLogin = false; updateControls(); }
});

$("qr-image").addEventListener("error", () => {
  $("qr-state").textContent = "二维码图片加载失败，请刷新重试";
  showFeedback("二维码图片无法显示，请重新生成二维码。", true);
});

$("account-check").addEventListener("click", async () => {
  if (!usable || checking) return;
  checking = true;
  updateControls();
  try {
    const response = await apiPost("account/check");
    if (response.account || Object.hasOwn(response, "has_credential")) renderStatus({ account: response.account || response });
    await refreshStatus();
    const account = lastStatus.account || {};
    const checkedMessage = account.logged_in === true ? "登录有效，账号已连接。"
      : account.logged_in === null ? "暂时无法确认账号状态，请查看账号提示并稍后再检查。"
        : "当前账号尚未登录或凭证已失效，请重新扫码。";
    showFeedback(checkedMessage, account.logged_in !== true);
  } catch (error) { showFeedback("检查登录失败：" + errorText(error), true); }
  finally { checking = false; updateControls(); }
});

$("login-logout").addEventListener("click", async () => {
  if (!usable || loggingOut) return;
  loggingOut = true;
  updateControls();
  try {
    await apiPost("login/logout");
    stopLogin(true);
    renderStatus({ account: { logged_in: false, has_credential: false } });
    showFeedback("已退出账号，本地登录凭证已清除。");
    await refreshStatus();
  } catch (error) { showFeedback("退出失败：" + errorText(error), true); }
  finally { loggingOut = false; updateControls(); }
});

$("analyze-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!usable || submitting) return;
  const url = $("video-url").value.trim();
  if (!url) { $("video-url").focus(); return; }
  submitting = true;
  updateControls();
  try {
    const response = await apiPost("analyze", { url, umo: $("test-session").value });
    if (response.task) {
      const tasks = [response.task, ...(lastStatus.tasks || []).filter((task) => task.id !== response.task.id)];
      renderStatus({ tasks });
    }
    showFeedback(dirty ? "任务已创建，使用当前已保存的设置。页面修改尚未保存。" : "解析任务已创建，可在最近任务中查看进度。");
    await refreshStatus();
  } catch (error) { showFeedback("创建任务失败：" + errorText(error), true); }
  finally { submitting = false; updateControls(); }
});

$("visual-test-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!usable || testingVisual) return;
  if (!lastStatus.settings?.visual_enabled) {
    showFeedback("请先启用画面阅读并保存设置。", true);
    return;
  }
  const url = $("video-url").value.trim();
  if (!url) { $("video-url").focus(); showFeedback("先在上方填写视频链接或 BV 号。", true); return; }
  const question = $("visual-question").value.trim() || "请描述采样画面，并识别其中清晰可读的文字。";
  testingVisual = true;
  $("visual-result").hidden = true;
  updateControls();
  try {
    const response = await apiPost("visual/analyze", { url, question });
    if (disposed) return;
    renderVisualResult(response);
    showFeedback(demoMode ? "演示画面已生成，未连接视频或模型服务。" : dirty ? "画面测试完成，使用已保存设置；页面修改尚未保存。" : "画面测试完成，仅在本页显示，没有发送到 QQ。");
  } catch (error) { showFeedback("画面测试失败：" + errorText(error), true); }
  finally { testingVisual = false; updateControls(); }
});

$("task-list").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-task-action]");
  if (!button || !usable) return;
  const id = button.dataset.taskId;
  if (taskActions.has(id)) return;
  taskActions.add(id);
  updateControls();
  try {
    const action = button.dataset.taskAction;
    const response = await apiPost("tasks/" + action, { id });
    if (action === "cancel" && response.ok === false) throw new Error("任务可能已结束，当前无法取消，请刷新任务列表。");
    if (response.task) renderStatus({ tasks: [response.task, ...(lastStatus.tasks || []).filter((task) => task.id !== response.task.id)] });
    showFeedback(action === "retry" ? "已重新创建解析任务。" : "已请求取消任务，正在释放处理资源。");
    const taskResponse = await apiGet("tasks");
    renderStatus({ tasks: taskResponse.tasks || [] });
  } catch (error) { showFeedback("任务操作失败：" + errorText(error), true); }
  finally { taskActions.delete(id); renderTasks(lastStatus.tasks, true); updateControls(); scheduleStatus(); }
});

$("refresh").addEventListener("click", () => { refreshStatus(true); digestUI?.refresh(true); });
$("refresh-tasks").addEventListener("click", async () => {
  try {
    const response = await apiGet("tasks");
    renderStatus({ tasks: response.tasks || [] });
    scheduleStatus();
  } catch (error) { showFeedback("刷新任务失败：" + errorText(error), true); }
});
$("dismiss-feedback").addEventListener("click", () => { $("feedback").hidden = true; });

document.addEventListener("visibilitychange", () => {
  clearStatusTimer();
  clearLoginTimer();
  if (!document.hidden && !disposed && usable) {
    refreshStatus();
    if (loginKey) pollLogin();
  }
});
window.addEventListener("pagehide", () => { disposed = true; clearStatusTimer(); clearLoginTimer(); });
window.addEventListener("pageshow", (event) => {
  if (event.persisted) { disposed = false; refreshStatus(); scheduleLogin(); }
});

function createDemoBridge() {
  const state = {
    version: "0.3.5 · 演示", account: { has_credential: false, logged_in: false },
    settings: { ...DEFAULTS, group_ids: ["123456789", "987654321"] },
    diagnostics: { ffmpeg: true, local_whisper: false },
    providers: { chat: [{ id: "deepseek-chat", name: "DeepSeek · Chat（文字）" }, { id: "gemini-vision-demo", name: "Gemini · 多模态（演示）" }], stt: [{ id: "openai-whisper", name: "OpenAI · Whisper" }] },
    sessions: [{ umo: "demo:group:123456789", label: "QQ 群 · 示例交流群" }],
    tasks: [
      { id: "demo-1", status: "running", stage: "transcribing", title: "一块芯片，是怎样制造出来的？", url: "https://www.bilibili.com/video/BV1xx411c7mD", progress: 62, created_at: "2026-10-24T21:40:00+08:00", updated_at: "2026-10-24T21:41:00+08:00" },
      { id: "demo-2", status: "completed", stage: "done", title: "用一个小实验，理解注意力机制", url: "https://www.bilibili.com/video/BV1xx411c7mE", progress: 100, result: "【演示结果】\n视频用一个简化实验说明了注意力机制如何根据上下文分配权重。\n\n读取范围：B 站字幕全文。\n你可以继续追问：这个实验有哪些局限？", created_at: "2026-10-24T21:30:00+08:00", updated_at: "2026-10-24T21:31:00+08:00" },
      { id: "demo-3", status: "failed", title: "一次周末的城市漫步", url: "https://www.bilibili.com/video/BV1xx411c7mF", progress: 18, error: "【演示错误】字幕读取失败。可检查登录状态后重新解析。", created_at: "2026-10-24T21:20:00+08:00", updated_at: "2026-10-24T21:21:00+08:00" },
    ],
  };
  const copy = (value) => JSON.parse(JSON.stringify(value));
  const digestDemo = createDigestDemo(state.sessions);
  function demoQr() {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 180;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, 180, 180);
    ctx.fillStyle = "#162d35";
    for (let x = 2; x < 28; x += 1) for (let y = 2; y < 28; y += 1) {
      if ((x * 17 + y * 13 + x * y) % 7 < 3) ctx.fillRect(x * 6, y * 6, 5, 5);
    }
    ctx.fillStyle = "#fff"; ctx.fillRect(27, 70, 126, 38);
    ctx.fillStyle = "#087f85"; ctx.font = 'bold 15px "Microsoft YaHei",sans-serif';
    ctx.textAlign = "center"; ctx.fillText("演示 · 请勿扫码", 90, 95);
    return canvas.toDataURL("image/png");
  }
  function demoFrame(seconds = 30) {
    const canvas = document.createElement("canvas");
    canvas.width = 640; canvas.height = 360;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#172d35"; ctx.fillRect(0, 0, 640, 360);
    ctx.fillStyle = "#203e46"; ctx.fillRect(32, 30, 576, 290);
    ctx.fillStyle = "#4bd0d1"; ctx.font = 'bold 24px "Microsoft YaHei",sans-serif';
    ctx.fillText("演示画面 · 非真实视频", 62, 89);
    ctx.fillStyle = "#e2eeee"; ctx.font = '22px "Microsoft YaHei",sans-serif';
    ctx.fillText("注意力：根据上下文分配权重", 62, 158);
    ctx.fillStyle = "#91aeb8"; ctx.font = '18px "Microsoft YaHei",sans-serif';
    ctx.fillText("画面文字识别 / OCR 示例", 62, 218);
    ctx.fillText("采样时间 " + visualTimestamp(seconds), 62, 277);
    return canvas.toDataURL("image/jpeg", 0.85);
  }
  return {
    ready: async () => ({}),
    apiGet: async (endpoint) => {
      const digest = digestDemo.get(endpoint);
      return digest !== undefined ? digest : endpoint === "status" ? copy(state) : { tasks: copy(state.tasks) };
    },
    apiPost: async (endpoint, body) => {
      const digest = digestDemo.post(endpoint, body);
      if (digest !== undefined) return digest;
      if (endpoint === "settings") { state.settings = { ...state.settings, ...body }; return { settings: copy(state.settings) }; }
      if (endpoint === "login/start") return { key: "demo-only", qr_image: demoQr(), expires_in: 180 };
      if (endpoint === "login/poll") return { state: "waiting" };
      if (endpoint === "login/logout") { state.account = { logged_in: false, has_credential: false }; return { ok: true }; }
      if (endpoint === "account/check") return { account: copy(state.account) };
      if (endpoint === "visual/analyze") {
        const parseTime = (value) => value.split(":").reduce((total, part) => total * 60 + Number(part), 0);
        const density = state.settings.visual_frames_per_minute;
        const maximum = state.settings.visual_max_frames;
        const question = String(body.question || "");
        const times = [...question.matchAll(/(?<!\d)(?:\d{1,2}:)?\d{1,2}:\d{2}(?!\d)/g)].map((match) => parseTime(match[0]));
        const ranged = times.length >= 2 && /[-–—~～至到]/.test(question);
        const discrete = times.length > 0 && !ranged;
        const start = ranged ? Math.min(times[0], times[1]) : discrete ? Math.min(...times) : 0;
        const end = ranged ? Math.max(times[0], times[1]) : discrete ? Math.max(...times) : 600;
        const wanted = discrete ? times.length : Math.max(1, Math.ceil((end - start) / 60 * density));
        const target = Math.min(maximum, wanted);
        const stamps = discrete ? times.slice(0, target) : Array.from({length: target}, (_, index) => start + (end - start) * (index + 0.5) / target);
        return {
          frames: stamps.map((timestamp) => ({ timestamp, image_url: demoFrame(timestamp), width: 640, height: 360, source: "demo" })),
          sampling: { mode: ranged ? "range" : discrete ? "timestamps" : "overview", requested_density: density, scope_start: start, scope_end: end, wanted_count: wanted, planned_count: target, actual_count: stamps.length, limit_applied: wanted > maximum, effective_frames_per_minute: discrete ? null : stamps.length / ((end - start) / 60), payload_limited: false },
          note: "【演示结果】以10分钟示例视频或所填区间演示采样数量，所有画面由页面生成，没有下载视频或调用模型。",
          description: "【演示转述】示例画面为深色课件，显示“注意力：根据上下文分配权重”。仅展示采样与识字界面，不是对真实视频的识别。",
        };
      }
      if (endpoint === "analyze" || endpoint === "tasks/retry") {
        const prior = state.tasks.find((task) => task.id === body.id);
        const task = { id: "demo-" + Date.now(), title: prior?.title || "演示解析任务", url: prior?.url || body.url, status: "queued", stage: "queued", progress: 0, created_at: new Date().toISOString() };
        state.tasks.unshift(task);
        return { task: copy(task) };
      }
      if (endpoint === "tasks/cancel") { const task = state.tasks.find((item) => item.id === body.id); if (task) task.status = "cancelled"; return { ok: true }; }
      throw new Error("未知的演示接口。");
    },
  };
}

async function initialize() {
  applySettings(DEFAULTS);
  updateControls();
  if (demoMode) { bridge = createDemoBridge(); $("demo-banner").hidden = false; }
  if (!bridge || typeof bridge.ready !== "function" || typeof bridge.apiGet !== "function" || typeof bridge.apiPost !== "function") {
    $("unavailable-banner").hidden = false;
    $("connection").textContent = "未连接";
    $("connection").className = "connection error";
    $("ffmpeg-status").textContent = "尚未连接，无法检查运行环境";
    return;
  }
  let readyTimeout;
  try {
    await Promise.race([bridge.ready(), new Promise((_, reject) => { readyTimeout = setTimeout(() => reject(new Error("连接 AstrBot 超时，请从插件视图重新打开页面。")), 8000); })]);
    if (disposed) return;
    usable = true;
    updateControls();
    await refreshStatus();
  } catch (error) {
    $("unavailable-banner").hidden = false;
    $("connection").textContent = "未连接";
    $("connection").className = "connection error";
    showFeedback(errorText(error), true);
  } finally { clearTimeout(readyTimeout); }
}

digestUI = createDigestWorkspace({
  apiGet, apiPost, textNode, showFeedback, errorText, safeHttpUrl, formatTime,
  isUsable: () => usable && !disposed,
  canPoll,
  onOpenReader: () => refreshStatus(),
});

initialize();
