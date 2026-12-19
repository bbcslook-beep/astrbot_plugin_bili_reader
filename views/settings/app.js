import { createStudio, studioDemo } from "./studio.js";
import { createExplore, exploreDemo } from "./explore.js";
import { createDigestWorkspace, createDigestDemo } from "./digests.js";

const $ = (id) => document.getElementById(id);
const DEFAULTS = {
  memory_enabled: false, memory_days: 90, embedding_provider_id: "", rerank_provider_id: "",
  interest_enabled: false, interest_seeds: "", impression_enabled: false, impression_daily_limit: 8,
  ack_enabled: true, ack_name: "逆夏夏", ack_messages: "", multi_share: false, chat_guidance: "",
  visual_sampling: "uniform", native_video_auto: false, native_video_highlight: false,
  chat_search: false, agent_tools: false,
  enabled: true, group_ids: [], private_enabled: true, trigger_mode: "auto",
  chat_provider_id: "", stt_provider_id: "", asr_enabled: true,
  max_video_minutes: 60, max_audio_mb: 100, chunk_seconds: 180, cache_hours: 168,
  context_minutes: 120, max_queue: 12, reply_chars: 1800, chunk_chars: 7000,
  request_timeout: 45,
  visual_enabled: true, visual_auto_enabled: true, visual_mode: "direct", visual_layout: "frames", visual_source: "video", vision_provider_id: "",
  visual_frames_per_minute: 4, visual_max_frames: 24, visual_frame_width: 1920, visual_max_video_mb: 128,
  native_video_provider_id: "", native_video_max_seconds: 15, native_video_fps: 1, native_video_audio: false,
};
const NUMBER_FIELDS = {
  memory_days: [7, 365],
  impression_daily_limit: [1, 50],
  max_video_minutes: [1, 240], max_audio_mb: [10, 300], chunk_seconds: [30, 600],
  cache_hours: [1, 720], context_minutes: [1, 1440], max_queue: [1, 50],
  reply_chars: [300, 5000], chunk_chars: [2000, 12000], request_timeout: [10, 180],
  visual_frames_per_minute: [1, 12], visual_max_frames: [1, 64], visual_frame_width: [320, 1920], visual_max_video_mb: [16, 512],
  native_video_max_seconds: [5, 30], native_video_fps: [1, 4],
};
const ADAPTIVE_LIMITS = { visual_frames_per_minute: [1, 60], visual_max_frames: [1, 240] };
const VISUAL_PRIORITY = {
  visual_enabled: true, visual_auto_enabled: true, visual_sampling: "adaptive",
  visual_frames_per_minute: 12, visual_max_frames: 180, visual_frame_width: 1280,
  visual_layout: "sheet", visual_source: "video", native_video_fps: 2,
};
function numberLimits(key) {
  if ($("visual_sampling").value === "adaptive" && ADAPTIVE_LIMITS[key]) return ADAPTIVE_LIMITS[key];
  return NUMBER_FIELDS[key];
}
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
let testingNativeVideo = false;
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
let studio = null;
let explore = null;
let taskLimit = 10;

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
  $("visual-priority").disabled = !usable || saving;
  $("save-settings").textContent = saving ? "保存中…" : "保存设置 ↗";
  $("save-state").textContent = !usable ? "等待连接 AstrBot" : saving ? "正在保存…" : dirty ? "有尚未保存的修改" : "设置已同步";
  $("save-state").classList.toggle("dirty", dirty && !saving);
  $("login-start").disabled = !usable || startingLogin || loggingOut;
  $("login-start").textContent = startingLogin ? "正在生成二维码…" : loginKey ? "刷新二维码 ↗" : lastStatus.account?.logged_in ? "更换账号 ↗" : "扫码登录 ↗";
  $("account-check").disabled = !usable || checking || loggingOut;
  $("account-check").textContent = checking ? "检查中…" : "检查登录";
  $("login-logout").disabled = !usable || loggingOut;
  $("login-logout").textContent = loggingOut ? "退出中…" : "退出账号";
  $("analyze-button").disabled = !usable || submitting || !lastStatus.settings?.enabled;
  $("analyze-button").textContent = submitting ? "正在创建任务…" : "开始解析 →";
  $("visual-test-button").disabled = !usable || testingVisual || testingNativeVideo || !lastStatus.settings?.enabled || !lastStatus.settings?.visual_enabled;
  $("visual-test-button").textContent = testingVisual ? "正在抽帧并识别…" : "测试看画面 / OCR →";
  $("native-video-test-button").disabled = !usable || testingVisual || testingNativeVideo ||
    !lastStatus.settings?.enabled || !lastStatus.settings?.visual_enabled || !lastStatus.settings?.native_video_provider_id;
  $("native-video-test-button").textContent = testingNativeVideo ? "正在裁片并分析…" : "试读 Gemini 原生视频 →";
  $("native-video-test-hint").textContent = lastStatus.settings?.native_video_provider_id
    ? "使用已保存设置，每秒 " + (lastStatus.settings.native_video_fps ?? 1) + " 帧，最多 " + lastStatus.settings.native_video_max_seconds + " 秒。可指定时间点或区间，未指定时读取开头。"
    : "请先在左侧选择 Gemini 原生视频模型并保存。";
  document.querySelectorAll("[data-task-action]").forEach((button) => {
    button.disabled = !usable || taskActions.has(button.dataset.taskId);
  });
  updateSttHint();
  updateVisualHint();
  $("memory-hint").textContent = !$("memory_enabled").checked
    ? "长期记忆已关闭。普通视频阅读和近期追问仍然可用。"
    : ($("embedding_provider_id").value ? "向量与关键词混合检索" : "本地关键词检索") +
      ($("rerank_provider_id").value ? " · 使用模型重排序" : " · 使用默认排序") +
      "。在“探索与记忆”中可查看片段、导入现有资料和清除记忆。";
  $("journal-hint").textContent = !$("memory_enabled").checked
    ? "需要先启用长期记忆。关闭记忆会暂停兴趣排序和生成感想，保留以下设置。"
    : "在“探索与记忆 → 兴趣与感想”查看结果。只在收到「B站感想」指令时回复，不主动插话。";
  digestUI?.updateAvailability();
  studio?.sync();
  explore?.sync();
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
  optionsFor($("native_video_provider_id"), lastStatus.providers?.native_video, values.native_video_provider_id, "未启用");
  optionsFor($("embedding_provider_id"), lastStatus.providers?.embedding, values.embedding_provider_id, "仅用关键词");
  optionsFor($("rerank_provider_id"), lastStatus.providers?.rerank, values.rerank_provider_id, "按检索结果排序");
  $("visual_sampling").dataset.previous = values.visual_sampling;
  $("visual-preset-note").hidden = true;
  $("visual-limits-note").hidden = true;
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
    } else if (key === "interest_seeds") {
      const terms = control.value.split(/[\r\n,，、]+/).map(s=>s.trim()).filter(Boolean);
      const unique = [...new Map(terms.map(t=>[t.toLowerCase(),t])).values()];
      if (unique.length>10 || unique.some(t=>[...t].length>24)) {
        control.focus();
        throw new Error("起始兴趣最多 10 个，每个最多 24 字。");
      }
      settings[key] = unique.join("\n");
    } else if (NUMBER_FIELDS[key]) {
      const value = Number(control.value);
      const [minimum, maximum] = numberLimits(key);
      if (!control.value.trim() || !Number.isInteger(value) || value < minimum || value > maximum) {
        control.closest("details")?.setAttribute("open", "");
        control.focus();
        const label = document.querySelector('label[for="' + key + '"]')?.textContent || key;
        throw new Error(label + " 需要填写 " + minimum + "–" + maximum + " 之间的整数。");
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

function visualSeconds(text) {
  const parts = text.trim().replaceAll("：", ":").split(":");
  const seconds = parts.pop();
  if (!/^\d+(?:\.\d+)?$/.test(seconds) || parts.length > 2 ||
      parts.some(part => !/^\d+$/.test(part)) || (parts.length && Number(seconds) >= 60) ||
      (parts.length === 2 && Number(parts[1]) >= 60)) return NaN;
  return parts.reduce((total, part) => total * 60 + Number(part), 0) * 60 + Number(seconds);
}

function overviewTarget(seconds, density, maximum) {
  const wanted = Math.max(1, Math.ceil(seconds / 60 * density));
  return { wanted, count: Math.min(wanted, maximum) };
}

function updateSamplingPreview() {
  const seconds = visualSeconds($("visual-duration").value);
  const density = Number($("visual_frames_per_minute").value);
  const maximum = Number($("visual_max_frames").value);
  const hint = $("visual-sampling-hint");
  const invalid = !Number.isInteger(density) || density < 1 || density > numberLimits("visual_frames_per_minute")[1] ||
    !Number.isInteger(maximum) || maximum < 1 || maximum > numberLimits("visual_max_frames")[1];
  $("visual-comparison").hidden = invalid || !(seconds > 0);
  hint.classList.toggle("warning", $("visual-comparison").hidden);
  if ($("visual-comparison").hidden) {
    hint.textContent = invalid ? "请按所选策略的范围填写整数密度和总上限。" : "请输入正数秒数或有效时长，例如 90 或 01:30。";
    return;
  }
  const current = overviewTarget(seconds, density, maximum);
  const original = overviewTarget(seconds, DEFAULTS.visual_frames_per_minute, DEFAULTS.visual_max_frames);
  const scale = Math.max(original.count, current.count);
  for (const [name, target] of [["current", current], ["default", original]]) {
    $("visual-" + name + "-bar").style.width = (target.count / scale * 100) + "%";
    $("visual-" + name + "-count").textContent = target.count + " 帧";
  }
  const effective = current.count * 60 / seconds;
  hint.textContent = seconds + " 秒概览预计 " + current.count + " 帧" +
    (current.wanted > maximum ? "。按密度需 " + current.wanted + " 帧，受单次上限限制，平均每分钟" +
      (effective < .01 ? "不到 0.01" : "约 " + Number(effective.toFixed(2))) + " 帧" : "") +
    "。默认每分钟 " + DEFAULTS.visual_frames_per_minute + " 帧、最多 " + DEFAULTS.visual_max_frames +
    " 帧，同样时长预计 " + original.count + " 帧。实际帧数可能更少。";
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
  const strategy = $("visual_sampling").value;
  const adaptive = strategy === "adaptive";
  const missingForClip = [];
  if (!adaptive) missingForClip.push("选择分段精读");
  if (economy) missingForClip.push("将画面来源设为视频解码");
  if (!automatic) missingForClip.push("开启自动判断");
  if (!$("native_video_auto").checked) missingForClip.push("开启聊天时自动分析动作片段");
  if (!$("native_video_provider_id").value) missingForClip.push("选择 Gemini 原生模型");
  const clipHint = $("native-highlight-hint");
  clipHint.hidden = !$("native_video_highlight").checked;
  clipHint.classList.toggle("warning", missingForClip.length > 0);
  clipHint.textContent = missingForClip.length
    ? "联看暂不生效，还需" + missingForClip.join("、") + "。"
    : "联看条件已满足。仅聊天追问会触发，手动试读仍使用指定时间或视频开头。";
  const densityMax = numberLimits("visual_frames_per_minute")[1];
  const frameMax = numberLimits("visual_max_frames")[1];
  $("visual_frames_per_minute").max = String(densityMax);
  $("visual_max_frames").max = String(frameMax);
  $("visual-strategy-hint").textContent = (adaptive
    ? "FFmpeg 分段探测，静态画面少取，镜头变化处加密。概览优先覆盖整段，必要时压缩图片。"
    : strategy === "scene"
      ? "FFmpeg 快速扫描全片，在各时间段优先选取变化明显的画面。"
      : "按时间均匀取帧。快速动作或频繁切镜可选分段精读。") +
    (strategy !== "uniform" ? "故事板或探测失败时改用均匀采样。" : "") +
    "每分钟 1–" + densityMax + " 帧，每次 1–" + frameMax + " 帧。";
  $("visual-scope-hint").textContent = "概览按当前分 P 计算，指定区间按区间时长计算。" +
    (adaptive ? "明确指定不超过 30 秒的区间，如「看 00:30–00:42 的画面」，目标至少每秒 1 帧，仍受总上限约束。" : "") +
    "指定时刻只看该处，视频解码优先保留高清细节。";
  updateSamplingPreview();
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

function formatMediaBytes(value) {
  return Number.isFinite(value) && value >= 0 ? (value / 1024).toFixed(0) + " KiB" : "未报告";
}

function renderNativeVideoResult(result) {
  const description = typeof result?.description === "string" ? result.description.trim() : "";
  if (!description || !Number.isFinite(result.start_seconds) || !Number.isFinite(result.end_seconds) ||
      result.end_seconds <= result.start_seconds) throw new Error("没有收到有效的片段分析。");
  const tokens = result.usage || {};
  const parts = [
    "原片 " + result.start_seconds.toFixed(2) + "–" + result.end_seconds.toFixed(2) + " 秒",
    result.audio ? "含声音" : "无声音",
    ...(Number.isFinite(result.fps) ? ["模型采样 " + result.fps + " 帧/秒"] : []),
    "上传 " + formatMediaBytes(result.byte_size),
    "模型 " + String(result.model || result.provider_id || "未报告"),
    "输入 token：" + (Number.isInteger(tokens.prompt_tokens) ? tokens.prompt_tokens : "未报告"),
    "总 token：" + (Number.isInteger(tokens.total_tokens) ? tokens.total_tokens : "未报告"),
  ];
  $("native-video-result-note").textContent = parts.join(" · ") + "\n" + String(result.note || "分析仅覆盖该片段。");
  $("native-video-description").textContent = description.slice(0, 12000);
  $("native-video-result").hidden = false;
}

function renderVisualResult(result) {
  const sampling = result?.sampling || {};
  const cap = sampling.requested_mode === "adaptive" || sampling.actual_mode === "adaptive"
    ? ADAPTIVE_LIMITS.visual_max_frames[1] : NUMBER_FIELDS.visual_max_frames[1];
  const frames = Array.isArray(result?.frames) ? result.frames.slice(0, cap) : [];
  const fragment = document.createDocumentFragment();
  let count = 0;
  frames.forEach((frame) => {
    const source = frame?.image_url;
    if (typeof source !== "string" || source.length > 4 * 1024 * 1024 || !/^data:image\/(?:jpeg|png|webp);base64,[a-z0-9+/=\s]+$/i.test(source)) return;
    const figure = textNode("figure", "", "visual-frame");
    const image = document.createElement("img");
    image.loading = "lazy";
    image.decoding = "async";
    image.alt = "视频采样画面 " + visualTimestamp(frame.timestamp);
    image.src = source;
    const dimensions = Number.isInteger(frame.width) && frame.width > 0 && Number.isInteger(frame.height) && frame.height > 0
      ? " · " + frame.width + "×" + frame.height + " 像素" : "";
    if (dimensions) image.style.aspectRatio = frame.width + " / " + frame.height;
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
  $("visual-frame-list").scrollTop = 0;
  const names = { adaptive: "分段精读", scene: "智能采样", timestamps: "指定时刻采样", uniform: "均匀采样" };
  const mode = sampling.actual_mode || sampling.mode;
  const summary = [names[mode] || "采样画面"];
  if (sampling.focus) summary.push("短区间目标 1 帧/秒");
  else if (mode !== "timestamps" && sampling.requested_density > 0) summary.push("目标 " + sampling.requested_density + " 帧/分钟");
  summary.push("本次实际显示 " + count + " 帧");
  if (mode === "adaptive") {
    if (Number.isInteger(sampling.segment_count)) summary.push("探测 " + sampling.segment_count + " 段");
    if (Number.isInteger(sampling.refined_count)) summary.push("变化处加采 " + sampling.refined_count + " 帧");
    if (sampling.saved_count > 0) summary.push("省去相似画面 " + sampling.saved_count + " 帧");
  }
  if (sampling.compressed_count > 0) summary.push("已压缩 " + sampling.compressed_count + " 帧");
  if (sampling.payload_limited) summary.push("已达到图片总大小限制");
  else if (sampling.limit_applied) summary.push("已达到单次总上限");
  if (sampling.fallback_reason) summary.push(sampling.fallback_reason);
  const packing = result.packing || {};
  const inputNote = Number.isInteger(packing.image_count) && Number.isInteger(packing.frame_count)
    ? "\n模型收到 " + packing.image_count + " 张图（覆盖 " + packing.frame_count + " 帧）" +
      " · 图片数据 " + formatMediaBytes(packing.input_bytes) + "（逐帧 " + formatMediaBytes(packing.original_bytes) + "）" +
      (packing.layout === "sheet" ? " · 拼图，原帧见下方" : packing.requested_layout === "sheet" ? " · 本轮保留逐帧" : "")
    : "";
  const usageNote = Number.isInteger(result.usage?.prompt_tokens)
    ? " · 输入 token：" + result.usage.prompt_tokens + " · 总 token：" + result.usage.total_tokens
    : "";
  $("visual-result-note").textContent = (summary.join(" · ") + inputNote + usageNote + "\n" + String(result.note || "仅代表所示时刻，不代表看完整片。")).slice(0, 3000);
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
  const all = Array.isArray(tasks) ? tasks : [];
  const isActive = (t) => ["queued","running"].includes(t.status);
  const history = all.filter(t => !isActive(t));
  const items = [...all.filter(isActive), ...history.slice(0, taskLimit)];
  $("tasks-more").hidden = history.length <= taskLimit;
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
    if (task.status === "completed" && task.video_key) {
      const view = textNode("button", "打开阅读资料 →", "text-link");
      view.type = "button";
      view.addEventListener("click", () => studio?.open(task.video_key));
      item.append(view);
    }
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
  if (initialized && status.account &&
      (String(lastStatus.account?.uid || "") !== String(status.account.uid || "") ||
       Boolean(lastStatus.account?.has_credential) !== Boolean(status.account.has_credential))) {
    studio?.forget();
    explore?.forget();
  }
  lastStatus = { ...lastStatus, ...status };
  if (!initialized || forceSettings || !dirty) applySettings(lastStatus.settings);
  else {
    optionsFor($("chat_provider_id"), lastStatus.providers?.chat, $("chat_provider_id").value, "跟随当前会话");
    optionsFor($("stt_provider_id"), lastStatus.providers?.stt, $("stt_provider_id").value, "跟随当前会话");
    optionsFor($("vision_provider_id"), lastStatus.providers?.chat, $("vision_provider_id").value, "跟随当前会话");
    optionsFor($("native_video_provider_id"), lastStatus.providers?.native_video, $("native_video_provider_id").value, "未启用");
    optionsFor($("embedding_provider_id"), lastStatus.providers?.embedding, $("embedding_provider_id").value, "仅用关键词");
    optionsFor($("rerank_provider_id"), lastStatus.providers?.rerank, $("rerank_provider_id").value, "按检索结果排序");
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
      studio?.forget();
      explore?.forget();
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

function visualNotice(id, message) {
  $(id).textContent = message;
  $(id).hidden = false;
}

$("visual-priority").addEventListener("click", () => {
  if (!usable || saving) return;
  for (const [key, value] of Object.entries(VISUAL_PRIORITY)) {
    if ($(key).type === "checkbox") $(key).checked = value;
    else $(key).value = value;
  }
  $("visual_sampling").dataset.previous = "adaptive";
  $("visual-limits-note").hidden = true;
  dirty = true;
  updateControls();
  visualNotice("visual-preset-note", "已填入画面优先设置。请保存后再测试，模型和原生视频上传开关保持原值。");
});
$("visual-duration").addEventListener("keydown", event => {
  if (event.key === "Enter") event.preventDefault();
});
function settingsEdited(event) {
  if (event.target === $("visual-duration")) {
    updateSamplingPreview();
    return;
  }
  const strategy = $("visual_sampling");
  if (event.target === strategy && event.type === "change") {
    $("visual-preset-note").hidden = true;
    $("visual-limits-note").hidden = true;
    if (strategy.dataset.previous === "adaptive" && strategy.value !== "adaptive") {
      const changed = [];
      for (const key of Object.keys(ADAPTIVE_LIMITS)) {
        const max = numberLimits(key)[1];
        if (Number($(key).value) > max) {
          $(key).value = max;
          changed.push(key === "visual_max_frames" ? "单次上限降至 " + max + " 帧" : "密度降至每分钟 " + max + " 帧");
        }
      }
      if (changed.length) visualNotice("visual-limits-note", "已按所选策略调整，" + changed.join("，") + "。保存后生效。");
    }
    strategy.dataset.previous = strategy.value;
  } else if (event.target?.id?.startsWith("visual_") || event.target?.id === "native_video_fps") {
    $("visual-preset-note").hidden = true;
    if (Object.hasOwn(ADAPTIVE_LIMITS, event.target.id)) $("visual-limits-note").hidden = true;
  }
  dirty = true;
  updateControls();
}
$("settings-form").addEventListener("input", settingsEdited);
$("settings-form").addEventListener("change", settingsEdited);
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
    $("qr-help").textContent = demoMode ? "此图仅用于界面演示，请勿扫码。" : "使用哔哩哔哩手机客户端扫码。更换账号会清空原记忆和群兴趣，并暂停探索计划。";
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
  if (!await studio.confirmAction("确定退出 B 站账号？","本地凭证、资料库、长期记忆、群兴趣和探索记录将清空，自主浏览计划会暂停。已生成的日报和用量记录保留。")) return;
  if (!usable || loggingOut || disposed) return;
  loggingOut = true;
  updateControls();
  try {
    await apiPost("login/logout");
    studio?.forget();
    explore?.forget();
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
  if (!usable || testingVisual || testingNativeVideo) return;
  if (!lastStatus.settings?.visual_enabled) {
    showFeedback("请先启用画面阅读并保存设置。", true);
    return;
  }
  const url = $("video-url").value.trim();
  if (!url) { $("video-url").focus(); showFeedback("先在上方填写视频链接或 BV 号。", true); return; }
  const question = $("visual-question").value.trim() || (lastStatus.settings?.visual_layout === "sheet"
    ? "请简要描述采样画面的场景和有代表性的镜头。"
    : "请描述采样画面，并识别其中清晰可读的文字。");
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

$("native-video-test-button").addEventListener("click", async () => {
  if (!usable || testingNativeVideo || testingVisual || !lastStatus.settings?.enabled ||
      !lastStatus.settings?.visual_enabled || !lastStatus.settings?.native_video_provider_id) return;
  const url = $("video-url").value.trim();
  if (!url) { $("video-url").focus(); showFeedback("先在上方填写视频链接或 BV 号。", true); return; }
  const question = $("visual-question").value.trim() || "请描述片段中的主要动作和镜头顺序。";
  testingNativeVideo = true;
  $("native-video-result").hidden = true;
  updateControls();
  try {
    const result = await apiPost("video/native", { url, question });
    if (disposed) return;
    renderNativeVideoResult(result);
    showFeedback(demoMode ? "原生视频演示完成，未调用模型。" : dirty ? "视频试读完成，使用已保存设置。" : "视频试读完成，仅在本页显示。");
  } catch (error) { if (!disposed) showFeedback("原生视频试读失败：" + errorText(error), true); }
  finally { testingNativeVideo = false; if (!disposed) updateControls(); }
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

$("tasks-more").addEventListener("click", () => { taskLimit += 10; renderTasks(lastStatus.tasks, true); });
$("refresh").addEventListener("click", () => { refreshStatus(true); digestUI?.refresh(true); studio?.refresh(); explore?.refresh(); });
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

// The preview has a fixed ten-minute timeline. Both test buttons read the same scope.
const DEMO_DURATION = 600;
function demoVisualScope(question) {
  const text = question.replaceAll("：", ":").replaceAll("－", "-")
    .replace(/(?<![\d.:])(\d+(?:\.\d+)?)(\s*[-–—~～至到]\s*第?)(?=\d+(?:\.\d+)?\s*(分钟?|秒))/g, "$1$3$2");
  const tokens = [...text.matchAll(/(?<![\d.:])(?:(?:\d{1,2}:)?\d{1,3}:\d{2}(?:\.\d{1,3})?|(\d+(?:\.\d+)?)\s*分钟?(?:\s*(\d+(?:\.\d+)?)\s*秒)?|(\d+(?:\.\d+)?)\s*(?:秒|seconds?\b|s\b))/gi)];
  if (!tokens.length) return { mode: "overview", start: 0, end: DEMO_DURATION };
  const times = tokens.map(m => m[1] ? Number(m[1]) * 60 + Number(m[2] || 0) : m[3] ? Number(m[3]) : visualSeconds(m[0]));
  if (times.some(t => !Number.isFinite(t) || t > DEMO_DURATION)) throw new Error("请填写 10 分钟演示视频内的有效时间。");
  const range = tokens.some((token, i) => i && /^\s*[-–—~～至到]\s*第?$/.test(
    text.slice(tokens[i - 1].index + tokens[i - 1][0].length, token.index)
  ));
  if (range) {
    if (times.length !== 2 || times[0] >= times[1]) throw new Error("请指定一个起点早于终点的连续区间。");
    return { mode: "range", start: times[0], end: times[1] };
  }
  if (times.includes(DEMO_DURATION)) throw new Error("演示视频的指定时刻应早于 10:00。");
  const points = [...new Set(times)].sort((a, b) => a - b);
  if (points.length === 1 && /附近|前后|around|near/i.test(question)) {
    points.push(...[points[0] - 1, points[0] + 1].filter(t => t >= 0 && t < DEMO_DURATION));
  }
  return { mode: "timestamps", start: Math.min(...points), end: Math.max(...points), points };
}

function demoVisualPlan(settings, question) {
  const { start, end, points, mode } = demoVisualScope(question);
  const span = end - start;
  const density = settings.visual_frames_per_minute;
  const maximum = settings.visual_max_frames;
  const strategy = settings.visual_sampling;
  const adaptive = strategy === "adaptive";
  const focus = adaptive && mode === "range" && span <= 30;
  const wanted = points ? points.length : focus ? Math.ceil(span) : overviewTarget(span, density, maximum).wanted;
  const count = Math.min(maximum, wanted);
  const storyboard = settings.visual_source === "storyboard";
  const actual = points ? "timestamps" : focus || storyboard ? "uniform" : strategy;
  const stamps = points ? points.slice(0, count).sort((a, b) => a - b) : Array.from({ length: count }, (_, index) => {
    if (!adaptive) return start + span * (index + 1) / (count + 1);
    // Simulate a changing shot between quieter intervals every four samples.
    const shift = actual === "adaptive" && index - index % 4 + 4 <= count ? [0, .3, -.3, 0][index % 4] : 0;
    return start + span * (index + .5 + shift) / count;
  });
  const sampling = {
    mode, requested_mode: strategy, actual_mode: actual, focus, requested_density: density,
    scope_start: start, scope_end: end, wanted_count: wanted, planned_count: count,
    actual_count: stamps.length, limit_applied: wanted > maximum, payload_limited: false,
    fallback_reason: storyboard && !points && strategy !== "uniform" ? "故事板使用均匀采样。" : "",
    compressed_count: adaptive && !points && count > 64 ? count : 0,
  };
  if (actual === "adaptive") {
    sampling.segment_count = Math.ceil(count / 4);
    sampling.refined_count = Math.floor(count / 4);
  }
  return { stamps, sampling };
}

function createDemoBridge() {
  const state = {
    version: "1.1.0 · 演示", account: { has_credential: false, logged_in: false },
    compatibility: {astrbot:"4.30.5 · 演示",python:"3.12",verified:true,verified_versions:["4.29.1","4.30.5"],
      persona_api:"session",checks:{"注册管理接口":true,"对话模型":true,"会话模型选择":true,"消息投递":true,"人格选择":true}},
    settings: { ...DEFAULTS, group_ids: ["123456789", "987654321"] },
    diagnostics: { ffmpeg: true, local_whisper: false },
    providers: { chat: [{ id: "deepseek-chat", name: "DeepSeek · Chat（文字）" }, { id: "gemini-vision-demo", name: "Gemini · 多模态（演示）" }], stt: [{ id: "openai-whisper", name: "OpenAI · Whisper" }], native_video: [{ id: "gemini-vision-demo", name: "Gemini 原生视频（演示）" }] },
    sessions: [{ umo: "demo:GroupMessage:123456789", label: "QQ 群 · 示例交流群" }],
    tasks: [
      { id: "demo-1", status: "running", stage: "transcribing", title: "一块芯片，是怎样制造出来的？", url: "https://www.bilibili.com/video/BV1xx411c7mD", progress: 62, created_at: "2026-10-24T21:40:00+08:00", updated_at: "2026-10-24T21:41:00+08:00" },
      { id: "demo-2", status: "completed", stage: "done", title: "用一个小实验，理解注意力机制", video_key:"BV1xx411c7mE:1", url: "https://www.bilibili.com/video/BV1xx411c7mE", progress: 100, result: "【演示结果】\n视频用一个简化实验说明了注意力机制如何根据上下文分配权重。\n\n读取范围：B 站字幕全文。\n你可以继续追问：这个实验有哪些局限？", created_at: "2026-10-24T21:30:00+08:00", updated_at: "2026-10-24T21:31:00+08:00" },
      { id: "demo-3", status: "failed", title: "一次周末的城市漫步", url: "https://www.bilibili.com/video/BV1xx411c7mF", progress: 18, error: "【演示错误】字幕读取失败。可检查登录状态后重新解析。", created_at: "2026-10-24T21:20:00+08:00", updated_at: "2026-10-24T21:21:00+08:00" },
    ],
  };
  const copy = (value) => JSON.parse(JSON.stringify(value));
  const digestDemo = createDigestDemo(state.sessions);
  const demoApi = studioDemo(state);
  state.providers.embedding = [{id:"embed-demo", name:"中文向量模型 · 演示"}];
  state.providers.rerank = [{id:"rerank-demo", name:"中文重排序 · 演示"}];
  const exploreApi = exploreDemo(state);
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
  const frameCanvas = document.createElement("canvas");
  frameCanvas.width = 640; frameCanvas.height = 360;
  function demoFrame(seconds = 30) {
    const canvas = frameCanvas;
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
      if (["feeds","memory","journal"].includes(endpoint)) return exploreApi(endpoint, body);
      if (["batch","library","usage","sources"].includes(endpoint)) return demoApi(endpoint, body);
      const digest = digestDemo.post(endpoint, body);
      if (digest !== undefined) return digest;
      if (endpoint === "settings") { state.settings = { ...state.settings, ...body }; return { settings: copy(state.settings) }; }
      if (endpoint === "login/start") return { key: "demo-only", qr_image: demoQr(), expires_in: 180 };
      if (endpoint === "login/poll") return { state: "waiting" };
      if (endpoint === "login/logout") { state.account = { logged_in: false, has_credential: false }; return { ok: true }; }
      if (endpoint === "account/check") return { account: copy(state.account) };
      if (endpoint === "video/native") {
        const { mode, start, end } = demoVisualScope(String(body.question || ""));
        const limit = state.settings.native_video_max_seconds;
        if ((mode === "range" && end - start > limit) || (mode === "timestamps" && end - start >= limit)) {
          throw new Error("原生视频单次最多 " + limit + " 秒，请缩短区间或改用抽帧。");
        }
        if (mode === "range" && end - start < .125) throw new Error("请选取至少 0.125 秒的区间。");
        const from = mode === "range" ? start : mode === "overview" ? 0 :
          Math.max(0, Math.min((start + end - limit) / 2, DEMO_DURATION - limit));
        return {
          provider_id: state.settings.native_video_provider_id, model: "Gemini（演示）",
          start_seconds: from, end_seconds: mode === "range" ? end : from + limit,
          fps: state.settings.native_video_fps, audio: state.settings.native_video_audio, byte_size: 0, usage: {},
          note: "【演示】不下载视频，不调用模型。",
          description: "【演示结果】这里显示实际片段的动作、镜头顺序和声音描述。",
        };
      }
      if (endpoint === "visual/analyze") {
        const question = String(body.question || "");
        const { stamps, sampling } = demoVisualPlan(state.settings, question);
        const sheet = state.settings.visual_layout === "sheet" && stamps.length > 1 &&
          !/识字|读字|文字|文本|小字|字幕|水印|逐帧|放大|看清|细节|ocr/i.test(question);
        return {
          frames: stamps.map((timestamp) => ({ timestamp, image_url: demoFrame(timestamp), width: 640, height: 360, source: "demo" })),
          sampling,
          note: "【演示】" + (sheet ? "按每张最多 4 帧估算，可拼成 " + Math.ceil(stamps.length / 4) + " 张图。" : "本轮逐帧展示。") +
            "以上为 10 分钟示例视频的模拟数据，画面由页面生成，未下载视频或调用模型。",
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

studio = createStudio({ apiPost, textNode, showFeedback, errorText, formatTime, formatMediaBytes,
  refreshStatus, isUsable: () => usable && !disposed, status: () => lastStatus });
explore = createExplore({ apiPost, textNode, showFeedback, errorText, formatTime, safeHttpUrl,
  refreshStatus, isUsable: () => usable && !disposed && !loggingOut && !loginKey, status: () => lastStatus });
initialize();
