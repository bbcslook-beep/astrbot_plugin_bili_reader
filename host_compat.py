"""Small, read-only AstrBot interface probes. Never send credentials to a checker."""

from __future__ import annotations

import inspect
import sys

VERIFIED = ("4.29.1", "4.30.5")


def retrieval_providers(context, kind: str) -> list:
    """4.29 exposes rerank instances through ProviderManager only."""
    if kind not in {"embedding", "rerank"}:
        raise ValueError("未知检索服务")
    getter = getattr(context, f"get_all_{kind}_providers", None)
    if callable(getter):
        return list(getter() or [])
    manager = getattr(context, "provider_manager", None)
    return list(getattr(manager, f"{kind}_provider_insts", None) or [])


def _accepts(function, *args, **kwargs) -> bool:
    if not callable(function):
        return False
    try:
        inspect.signature(function).bind(*args, **kwargs)
    except (TypeError, ValueError):
        return False
    return True


def persona_api(manager) -> str:
    resolve = getattr(manager, "resolve_selected_persona", None)
    args = {"umo": "", "platform_name": ""}
    if _accepts(resolve, **args):
        return "session"
    if _accepts(resolve, **args, conversation_persona_id=None, provider_settings={}):
        return "conversation"
    return "unknown"


async def persona_prompt(context, umo: str) -> str:
    manager = context.persona_manager
    if not umo:
        persona = await manager.get_default_persona_v3()
    else:
        args = {"umo": umo, "platform_name": umo.split(":", 1)[0]}
        if persona_api(manager) == "conversation":
            conversations = context.conversation_manager
            cid = await conversations.get_curr_conversation_id(umo)
            record = await conversations.get_conversation(umo, cid) if cid else None
            args.update(
                conversation_persona_id=getattr(record, "persona_id", None),
                provider_settings=context.get_config(umo).get("provider_settings", {}),
            )
        # 4.30 resolves session overrides itself. Both layouts put the persona second.
        persona = (await manager.resolve_selected_persona(**args))[1]
    return (persona.get("prompt") or "") if persona else ""


def environment(context) -> dict:
    version = getattr(sys.modules.get("astrbot"), "__version__", None)
    api = persona_api(getattr(context, "persona_manager", None))
    probes = {
        "注册管理接口": _accepts(getattr(context, "register_web_api", None), "", None, [], ""),
        "对话模型": _accepts(
            getattr(context, "llm_generate", None),
            chat_provider_id="",
            prompt="",
            system_prompt="",
            tools=None,
        ),
        "会话模型选择": _accepts(getattr(context, "get_current_chat_provider_id", None), umo=None),
        "消息投递": _accepts(getattr(context, "send_message", None), "", None),
        "人格选择": api != "unknown",
    }
    return {
        "astrbot": version or "未知",
        "python": ".".join(map(str, sys.version_info[:3])),
        "verified_versions": list(VERIFIED),
        "verified": version in VERIFIED,
        "persona_api": api,
        "checks": probes,
    }
