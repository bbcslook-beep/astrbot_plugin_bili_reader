# 开发说明

[返回 README](../README.md)

## 本地检查

使用 Python 3.12+，将仓库目录命名为 `astrbot_plugin_bili_reader`，在仓库根目录执行：

```text
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -q
python -m ruff check .
python -m ruff format --check .
node --check views/settings/app.js
node --check views/settings/digests.js
node --check views/settings/studio.js
node --check views/settings/sources.js
node --check views/settings/explore.js
python scripts/build_preview.py
node scripts/verify_webui.cjs dist/BiliReader-1.1.0-preview.html
node scripts/verify_studio.cjs
node tests/test_digest_ui.cjs
node tests/test_sources_ui.cjs
node tests/test_explore_ui.cjs
python scripts/build_release.py
```

测试使用受控的 B站、STT、聊天模型和 QQ 替身，不需要真实账号或付费服务。存在 FFmpeg 时，还会使用本机生成的视频验证实际解码与帧时间。离线通过不等同于全部真实平台端到端通过，验证范围见 [TESTING.md](../TESTING.md)。

Node.js 只用于开发阶段的页面检查，插件运行不需要它。构建结果与 SHA-256 校验文件写入已忽略的 `dist/`；安装 ZIP 只包含运行文件及使用文档，不打包测试、Git 历史或运行数据。GitHub Actions 会自动执行相同检查，不会自动发布或连接真实账号。

Windows 受限环境若阻止 asyncio 初始化本地 socketpair，应在允许本地事件循环的普通开发终端执行测试。

## 管理页演示

运行 `python scripts/build_preview.py` 会在 `dist/` 生成单文件离线演示。它内联样式和脚本，强制使用演示数据，禁用宿主桥接、网络请求和外部视频链接。页面刷新后恢复初始状态。传入此 HTML 路径运行 `verify_webui.cjs` 可在 Node 中验证内联脚本初始化与五个标签页。运行 `verify_studio.cjs` 还会检查资料库和用量交互。独立的 `test_explore_ui.cjs` 检查浏览计划、推送确认、分 P 续读、兴趣跳转、感想生成与删除、记忆范围和向量补建。以上均使用模拟 DOM。

可使用本地 HTTP 服务打开 `views/settings/index.html?demo=1`，查看明确标识的模拟数据。演示不连接真实 B站账号、模型或 QQ。正常管理页通过 AstrBot 插件视图桥接调用鉴权接口。

## 宿主对接

在独立的 Python 3.12 环境中安装宿主与插件依赖，使用官方源码检查已构建的安装包。示例将 AstrBot 放在相邻的 `host` 目录。

```text
uv pip install -r ../host/pyproject.toml -r requirements.txt pyyaml
python scripts/verify_astrbot.py ../host dist/astrbot_plugin_bili_reader-1.1.0.zip --expected v4.30.5
```

该脚本会在临时目录使用宿主安装器解包和导入插件，检查 Web 请求、人格解析、QQ 事件和工具、Gemini 客户端识别、向量与重排序服务选择、混合检索、按人格写感想、分 P 计划以及热重载。测试使用构造的上下文和本地会话数据，不连接外部模型。源码的 `.github/workflows/host-compatibility.yml` 每周一检查 4.29.1、4.30.5 和 GitHub 最新稳定版，也可手动触发。需要将源码推送到启用 Actions 的仓库。出现失败时先查看失败步骤，修复后再更新 `host_compat.py` 的已验证版本列表。该检查不会自动升级用户的机器人。

接口依赖、数据边界和升级验证项见 [AstrBot 能力与边界](host-compatibility.md)。本机安装包由 `build_release.py` 生成，开发源码包含本节使用的脚本和测试。离线演示是独立文件，不应放进插件目录。

## 提交改动

修改后运行相关离线用例及 Ruff 检查。涉及网络访问、图片处理、引用关联或投递的变更，应覆盖相应失败、取消、大小限制和会话隔离路径。

不要提交运行数据、账号凭证、模型密钥、数据库、临时音视频或包含个人聊天记录的截图。更改已有来源代码时，应保留 [NOTICE.md](../NOTICE.md) 和 [THIRD_PARTY_LICENSES.md](../THIRD_PARTY_LICENSES.md) 中适用的声明。
