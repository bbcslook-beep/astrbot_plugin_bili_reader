# AstrBot 能力与边界

[返回 README](../README.md) · [使用指南](usage.md) · [验证记录](../TESTING.md)

插件面向 Python 3.12+、QQ 的 OneBot v11 消息数组和 aiocqhttp 适配器。声明兼容范围为 `>=4.29.1,<5`。1.1.0 的安装包已用以下两份官方源码完成加载、接口和热重载测试。

| 宿主 | 人格选择 | 消息来源 |
|---|---|---|
| [4.29.1](https://github.com/AstrBotDevs/AstrBot/tree/ec77b16eec6096dc75c76292ca329af08766af14) | 读取当前对话的 persona_id，传入旧接口 | 兼容没有 `event_kind` 的消息 |
| [4.30.5](https://github.com/AstrBotDevs/AstrBot/tree/153d3f119fbb090e3967e372856e661e30c23bc0) | 由宿主直接解析会话配置与覆盖项 | 只接收 `message`，跳过定时、后台任务和其他插件发出的 `agent_wakeup` |

设置页的“用量 → 运行环境”会在本机检查 Web API、模型调用与选择、消息投递、人格选择的接口签名。它会单独显示当前版本是否经过加载测试。其他版本可运行[宿主验证脚本](development.md#宿主对接)复核。升级至 4.30 前请阅读 [AstrBot 升级说明](https://github.com/AstrBotDevs/AstrBot/releases/tag/v4.30.0)，并先备份完整数据。

## 宿主与插件如何分工

| 需求 | 已核对的 AstrBot 入口 | 插件做法及限制 |
|---|---|---|
| 分享、唤醒与引用 | `AstrMessageEvent`、`is_at_or_wake_command`、消息组件与统一会话标识 | 先检查群白名单、私聊开关、自身消息和唤醒条件。引用依赖原消息内容、可信映射或 OneBot 回取，无法确认就提示资料不足。群内唤醒可包括配置的前缀。 |
| 人格与临时证据 | `on_llm_request`、`ProviderRequest.extra_user_content_parts`、`TextPart` 和 `ImageURLPart.mark_as_temp()` | 常规追问走宿主的当前人格，附加证据标为临时。独立的后台阅读、评分和章节生成使用中性指令。宿主仍可保存用户提问及最终回复。 |
| 长文本和图片 | `Context.llm_generate` 支持指定聊天服务、图片和音频等参数 | 按段读长字幕，生成笔记。需要看图时可用本轮多模态模型，也可先用另一个图片模型转述。能配置服务不代表上游支持图片。 |
| 观看感想 | 人格解析、`Context.llm_generate` 和会话模型选择 | 群与私聊跟随对应会话的人格，管理员范围用默认人格。生成时禁用工具，返回的主观文字与主题独立于原文。插件不实现主动插话。 |
| 语音转写 | `get_using_stt_provider_async`、按 ID 获取的 STT 服务及其 `get_text` | 插件用 FFmpeg 在本机分段，再调用所选 STT。宿主提供 `openai_whisper_selfhost` 适配器，本地模型及依赖需由部署方配置。 |
| 原生短视频 | Gemini 原生适配器 `ProviderGoogleGenAI` 提供异步客户端 | 复用已配置的客户端和模型，适配器提供请求锁时使用该锁，发送有上限的内联 MP4。该路径依赖宿主内部实现。其他模型仍可用抽帧。原生请求不经过通用聊天调用链，计费及网关支持由服务商决定。 |
| 记忆向量 | `Context.get_all_embedding_providers()`、`get_embeddings`、`get_embedding` | 批量生成片段向量，单独生成问题向量。更换模型或维度后忽略旧向量，可分批补建。 |
| 重排序 | 4.30.5 使用 `Context.get_all_rerank_providers()`，4.29.1 兼容 `provider_manager.rerank_provider_insts` | 校验 `RerankResult` 的原文索引与相关度。超时或返回异常时保留原排序。旧版的枚举路径依赖宿主内部实现。 |
| 智能体检索 | `astrbot.api.FunctionTool`、`ToolSet`、`ProviderRequest.func_tool`、`FunctionToolExecutor` | 只为相关请求复制工具集并加入搜索或回查，保留原工具。执行前复核事件身份、开关和会话。需要内置智能体及支持工具的模型。工具返回值可能出现在宿主日志和会话历史。 |
| 管理页 | `Context.register_web_api`、插件视图桥接的 `apiGet` 与 `apiPost` | 通过宿主鉴权访问。内嵌页允许脚本、表单和下载，危险操作使用页面内对话框。资料库和用量面向管理员，可见各会话的本地记录。 |
| 日报与主动投递 | `Context.send_message`、统一会话标识、插件生命周期 | 使用本地调度、持久化快照及逐目标投递记录。QQ 适配器的发送返回值无法证明用户已阅读。发送结果不明确时保留记录等待人工核对。宿主离线时无法实时发送。 |

## 升级时重点核查

1. 在 `astrbot/core/star/context.py` 核对模型选择、STT、网页 API 注册及主动消息的异步约定。在 `astrbot/core/provider/entities.py` 核对请求组装和 `TokenUsage` 的输入、输出与总量字段。
2. 检查 `astrbot/core/agent/message.py` 的临时内容过滤，以及 `astrbot/core/astr_agent_tool_exec.py` 的工具调用参数和返回对象。内置智能体以外的执行器可能跳过请求钩子。
3. 检查 `astrbot/core/provider/sources/gemini_source.py` 的异步客户端、模型 ID、请求锁和安全设置。短片服务不可用时，聊天自动模式尝试抽帧，手动试读会显示具体错误。
4. 核对 `dashboard/src/views/PluginViewPage.vue` 和 `astrbot/dashboard/plugin_page_bridge.js` 中的沙箱权限、API 包装与下载行为。管理页无需额外开放服务端口。
5. 先在测试会话验证扫码、单条分享、跨分 P 引用、纯文字模型看图、禁用时的停止行为和定时预览。确认测试群、内容与时间后再启用投递。

## 数据与调用范围

扫码凭证由插件保存在 AstrBot 数据目录。B 站接口负责登录、搜索及获取当前账号有权访问的内容。字幕、图片、音频和短片分别按启用项发给配置的模型服务。启用向量或重排序服务后，问题和视频文字也可能发给对应服务。4.30.5 会在构造后续普通对话上下文时过滤临时图文，但原始会话事件（如 `message.appended`、`context.rebased`）仍可能保留这些图文。第三方模型服务的留存策略另行生效。用量统计不包含宿主最终对话费用。缓存、历史和备份范围见[数据与备份](usage.md#数据与备份)。
