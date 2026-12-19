# Notices

B站阅读助手 is distributed under AGPL-3.0-or-later. See LICENSE. The storyboard adaptations described below retain their original MIT notices.

Design and API-flow references:

- Sampling overviews and looking more closely at selected time ranges were informed by the [OpenAI video understanding guide](https://developers.openai.com/api/docs/guides/tools-video-understanding). The plugin implements its own local detector and uses AstrBot providers. It does not call the OpenAI video tool.

- c1overzz/dsh-bili-scroll — MIT, Copyright (c) 2026 c1overzz; its bundled bilibili-mcp is MIT, Copyright (c) 2026 AGI_Ananas. The storyboard timestamp normalization, pvdata decoding and nearest-tile cropping flow in visual.py adapts the bili_frames implementation in vendor/bilibili-mcp/mcp_server.py. See THIRD_PARTY_LICENSES.md for both original notices and the MIT terms. Transport, current-CID selection, FFmpeg fallback, limits and AstrBot integration are implemented for this plugin.
- ZAKOsiesta/astrbot_plugin_video_context — reviewed for architecture, timestamped visual evidence and resource limits. No source files or code excerpts are incorporated; its visual scheduler and runtime are not bundled.
- AstrBotDevs/AstrBot — AGPL-3.0-or-later. This plugin imports its runtime API and follows its plugin view protocol.

Runtime dependencies are installed separately through requirements.txt, not bundled:

- bilibili-api-python — GPL-3.0-or-later, https://github.com/Nemo2011/bilibili-api
- aiohttp — Apache-2.0, https://github.com/aio-libs/aiohttp
- qrcode — BSD-3-Clause, https://github.com/lincolnloop/python-qrcode
- Pillow — HPND, https://github.com/python-pillow/Pillow
- tzdata — Apache-2.0; IANA timezone data is public domain, https://github.com/python/tzdata

FFmpeg is an external executable supplied by the deployment environment. This archive does not bundle FFmpeg, models, credentials or media.
