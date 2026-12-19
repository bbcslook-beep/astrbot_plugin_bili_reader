"""Load a built ZIP with a real AstrBot checkout and no external account or model calls."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PLUGIN = "astrbot_plugin_bili_reader"


async def verify(root: Path, archive: Path, expected: str | None):
    import astrbot
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.provider import ProviderRequest
    from astrbot.api.star import Context
    from astrbot.api.web import PluginRequest, bind_request_context
    from astrbot.core import persona_mgr
    from astrbot.core.message.components import Plain
    from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.provider.entities import RerankResult
    from astrbot.core.provider.provider import EmbeddingProvider, RerankProvider, STTProvider
    from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI
    from astrbot.core.star.updater import _PluginUpdater
    from packaging.specifiers import SpecifierSet
    from starlette.requests import Request

    version = astrbot.__version__
    if expected:
        assert version == expected.removeprefix("v"), version
    loader = _PluginUpdater()
    meta = loader.inspect_plugin_archive(str(archive))["metadata"]
    assert meta["name"] == PLUGIN and version in SpecifierSet(meta["astrbot_version"])
    target = root / "data" / "plugins" / PLUGIN
    copied = shutil.copyfile(archive, root / "test.zip")
    loader._extract_plugin_archive(str(copied), str(target))
    assert loader.inspect_plugin_directory(target)["metadata"] == meta
    module = importlib.import_module("data.plugins." + PLUGIN + ".main")
    assert module.VERSION == meta["version"]
    context = Context.__new__(Context)
    context.registered_web_apis = []
    context.provider_manager = SimpleNamespace(provider_insts=[], stt_provider_insts=[])
    config = {"agent": {"runtime": "astrbot", "config": {"persona": {"persona_id": "smoke"}}}}
    context.astrbot_config_mgr = SimpleNamespace(get_conf=lambda _: config, default_conf=config)
    context.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="old-conversation"),
        get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id="smoke")),
    )
    manager = persona_mgr.PersonaManager(None, context.astrbot_config_mgr)
    manager.personas_v3 = [{"name": "smoke", "prompt": "persona-ok"}]
    context.persona_manager = manager
    plugin = module.BiliReader(context)
    assert plugin.data_dir.resolve().is_relative_to(root)
    try:
        await plugin.initialize()
        routes = {route: handler for route, handler, _, _ in context.registered_web_apis}

        async def call(path, data=None, status=200):
            url = "/" + PLUGIN + "/" + path
            request = Request(
                {
                    "type": "http",
                    "method": "GET" if data is None else "POST",
                    "path": url,
                    "headers": [(b"content-type", b"application/json")],
                    "query_string": b"",
                },
                receive=AsyncMock(
                    return_value={"type": "http.request", "body": json.dumps(data).encode()}
                ),
            )
            with bind_request_context(PluginRequest(request, plugin_name=PLUGIN)):
                result = await routes[url]()
            assert result.status_code == status, result.body
            return json.loads(result.body)

        status = await call("status")
        checks = status["compatibility"]
        assert checks["astrbot"] == version and all(checks["checks"].values()), checks
        assert status["account"]["logged_in"] is False
        await call("settings", {"group_ids": ["101"], "agent_tools": True})
        await call("sources", {"action": "up", "value": "invalid"}, 400)
        assert (await call("library", {"action": "list"}))["total"] == 0
        assert not (await call("digests"))["subscriptions"]
        assert (await call("usage", {"days": 7}))["stats"]["events"] == 0

        prompt = "请在B站搜索潮汐"
        obj = AstrBotMessage()
        obj.type = MessageType.GROUP_MESSAGE
        obj.sender = MessageMember("111", "tester")
        obj.self_id, obj.group, obj.message_id = "999", Group("101"), "7"
        obj.session_id, obj.message_str, obj.message = "101", prompt, [Plain(prompt)]
        platform = PlatformMetadata("aiocqhttp", "offline", "qq")
        event = AstrMessageEvent(prompt, obj, platform, "101")
        event.is_at_or_wake_command = True
        await plugin.on_message(event)
        assert plugin.store.sessions()[0]["umo"] == str(event.unified_msg_origin)
        req = ProviderRequest(prompt=prompt)
        await plugin.attach_video_context(event, req)
        assert req.func_tool.get_tool("bili_search_recent")
        umo = str(event.unified_msg_origin)
        sink = SimpleNamespace(meta=lambda: platform, send_by_session=AsyncMock())
        context.platform_manager = SimpleNamespace(platform_insts=[sink])
        await plugin._deliver_digest(umo, "offline-report")
        sink.send_by_session.assert_awaited_once()
        session, chain = sink.send_by_session.await_args.args
        assert str(session) == umo and chain.chain[0].text == "offline-report"
        assert not chain.use_t2i_ and not chain.use_markdown_
        stt = Mock(spec=STTProvider)
        stt.get_text = AsyncMock(return_value="offline-transcript")
        stt.meta.return_value = SimpleNamespace(id="offline-stt")
        providers = context.provider_manager
        assert not (await call("feeds", {"action": "state"}))["plans"]
        assert not (await call("memory", {"action": "state"}))["stats"]["videos"]
        assert not (await call("journal", {"action": "state"}))["items"]
        embedding = Mock(spec=EmbeddingProvider)
        embedding.get_dim.return_value = 3
        embedding.get_model.return_value = "test-vector"
        embedding.meta.return_value = SimpleNamespace(id="embed", model="test-vector")
        embedding.get_embedding = AsyncMock(return_value=[0.0, 1.0, 0.0])
        embedding.get_embeddings = AsyncMock(
            side_effect=lambda texts: [[0.0, 1.0, 0.0] for _ in texts]
        )
        rerank = Mock(spec=RerankProvider)
        rerank.meta.return_value = SimpleNamespace(id="rerank", model="test-rerank")
        rerank.rerank = AsyncMock(return_value=[RerankResult(index=0, relevance_score=0.98)])
        providers.embedding_provider_insts = [embedding]
        providers.rerank_provider_insts = [rerank]
        choices = (await call("status"))["providers"]
        assert choices["embedding"][0]["id"] == "embed" and choices["rerank"][0]["id"] == "rerank"
        await call(
            "settings",
            {
                "memory_enabled": True,
                "embedding_provider_id": "embed",
                "rerank_provider_id": "rerank",
            },
        )
        models = importlib.import_module("data.plugins." + PLUGIN + ".models")
        for index, title in enumerate(("潮汐与月球", "潮汐与地形")):
            info = models.VideoInfo("BV1xx411c7m" + "DE"[index], 2, 3 + index, 1, title, "test", 60)
            material = models.Transcript(
                "subtitle", "zh", [models.Segment(8, 20, title + "的关系")]
            )
            result = await plugin.memory.remember(umo, info, material, "")
            assert result["embedded"] > 0, result
        recall = await call("memory", {"action": "query", "scope": umo, "query": "潮汐"})
        assert recall["items"] and recall["reranked"] and recall["mode"] == "hybrid", recall
        assert not (
            await call("memory", {"action": "query", "scope": "@library", "query": "潮汐"})
        )["items"]
        rerank.rerank.assert_awaited()
        providers.get_using_provider_async = AsyncMock(return_value=stt)
        assert await plugin._stt(root / "test.wav", umo) == "offline-transcript"
        stt.get_text.assert_awaited_once()
        if checks["persona_api"] == "session":
            from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent

            wake = AgentWakeupEvent(
                context=context,
                session=event.session,
                platform_meta=platform,
                prompt=prompt,
                source="cron",
            )
            assert not plugin._allowed(wake)
            with patch.object(persona_mgr, "get_overrides", AsyncMock(return_value={})):
                assert await plugin._persona(str(event.unified_msg_origin)) == "persona-ok"
            context.conversation_manager.get_curr_conversation_id.assert_not_awaited()
        else:
            with patch.object(persona_mgr.sp, "get_async", AsyncMock(return_value={})):
                assert await plugin._persona(str(event.unified_msg_origin)) == "persona-ok"
            context.conversation_manager.get_conversation.assert_awaited_once()

        gemini = ProviderGoogleGenAI(
            {
                "key": ["offline-placeholder"],
                "api_base": "https://example.invalid",
                "id": "offline",
                "type": "googlegenai_chat_completion",
                "model": "offline-model",
            },
            {},
        )
        try:
            assert module.native_video_provider_supported(gemini)
            providers.inst_map = {"offline": gemini}
            providers.provider_insts = [gemini]
            assert (await call("status"))["providers"]["native_video"][0]["id"] == "offline"
            providers.get_provider_by_id = AsyncMock(return_value=gemini)
            providers.get_using_provider_async = AsyncMock(return_value=gemini)
            assert plugin.native_video._resolve_provider(
                {"native_video_provider_id": "offline"}
            ) == ("offline", gemini)
            assert not plugin.store.settings()["native_video_highlight"]
            visual = {
                "visual_frames_per_minute": 12,
                "visual_max_frames": 180,
                "visual_sampling": "adaptive",
                "native_video_provider_id": "offline",
                "native_video_fps": 2,
                "native_video_highlight": True,
                "native_video_auto": True,
            }
            await call("settings", visual)
            await call("settings", {"visual_max_frames": 241}, 400)
            assert all(plugin.store.settings()[k] == v for k, v in visual.items())
            with patch.object(
                gemini,
                "text_chat",
                AsyncMock(return_value=SimpleNamespace(completion_text="offline-answer")),
            ) as chat:
                assert await plugin._generate("smoke", umo, "map") == "offline-answer"
                assert chat.await_args.kwargs["func_tool"] is None
                await call("settings", {"interest_enabled": True, "interest_seeds": "天文"})
                chat.return_value = SimpleNamespace(
                    completion_text=json.dumps(
                        {
                            "impression": "这段关于潮汐的解说让我想实地观察海岸。",
                            "topics": ["潮汐观测"],
                        }
                    )
                )
                overrides = (
                    patch.object(persona_mgr, "get_overrides", AsyncMock(return_value={}))
                    if checks["persona_api"] == "session"
                    else patch.object(persona_mgr.sp, "get_async", AsyncMock(return_value={}))
                )
                with overrides:
                    await call("journal", {"action": "write", "scope": umo, "key": info.key})
                    await asyncio.gather(*list(plugin.journal.pending.values()))
                journal = await call("journal", {"action": "state", "scope": umo})
                assert journal["today"] == 1 and journal["items"][0]["topics"] == ["潮汐观测"], (
                    journal
                )
                assert "persona-ok" in chat.await_args.kwargs["system_prompt"]
                assert "潮汐观测" in await plugin.journal.interests(umo)
                assert "潮汐观测" not in await plugin.journal.interests("@library")
                recipe = {"source": "parts", "value": info.bvid, "start_page": 2}
                result = await call("feeds", {"action": "save", "plan": recipe})
                assert result["plans"][0]["enabled"] is False
        finally:
            await gemini.terminate()

        replacement = module.BiliReader(context)
        try:
            await replacement.initialize()
            await plugin.terminate()
            plugin = None
            assert len(context.registered_web_apis) == len(routes)
            assert "潮汐观测" in await replacement.journal.interests(umo)
            assert all(replacement.store.settings()[k] == v for k, v in visual.items())
            assert replacement.feeds.state()["plans"][0]["start_page"] == 2
            assert all(
                handler not in routes.values() for _, handler, _, _ in context.registered_web_apis
            )
        finally:
            await replacement.terminate()
        assert not context.registered_web_apis
        print(
            f"PASS AstrBot {version} / {meta['version']} / {len(routes)} routes / "
            f"{checks['persona_api']} persona / QQ tools / delivery / STT / Gemini / "
            "adaptive video / hybrid recall / rerank / journal / series / reload"
        )
    finally:
        if plugin is not None:
            await plugin.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--expected")
    args = parser.parse_args()
    host = args.host.resolve(strict=True)
    archive = args.archive.resolve(strict=True)
    assert (host / "astrbot" / "__init__.py").is_file()
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        sys.path[:0] = [str(root), str(host)]
        os.environ["ASTRBOT_ROOT"] = str(root)
        original = Path.cwd()
        try:
            os.chdir(root)
            asyncio.run(verify(root, archive, args.expected))
        finally:
            os.chdir(original)


if __name__ == "__main__":
    main()
