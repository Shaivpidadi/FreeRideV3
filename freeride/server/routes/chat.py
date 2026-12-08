"""``POST /v1/chat/completions`` — OpenAI-compatible chat completions.

Cross-provider failover lives in :mod:`freeride.core.failover`. This
module owns the OpenAI Chat Completions envelope, streaming SSE
framing, and auto-model resolution for this route.

Streaming uses buffer-first-chunk failover: hold the first SSE event
until upstream confirms 200 + first chunk. Once the first chunk has
shipped to the client, mid-stream errors propagate as a truncated
stream (rare in practice; documented limitation).
"""

from __future__ import annotations

import logging
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from freeride.core.auto_model import (
    alias_map_for,
    candidates_by_provider,
    is_auto_model,
    resolve_auto_candidates,
)
from freeride.core.model_router import preset_from_model_id, reorder_providers_for_preset, PRESET_PROMO, promo_only
from freeride.core.chat_schema import ChatRequest, ChatStreamEvent
from freeride.core.cooldown import KeyCooldown
from freeride.core.events import emit as emit_event
from freeride.core.events import new_request_id
from freeride.core.failover import (
    FailoverContext,
    apply_force_provider,
    build_503_detail,
    record_health,
    resolve_provider_chain,
    suggestion,
    try_call_with_failover,
    try_stream_with_failover,
)
from freeride.core.health import sort_by_health
from freeride.core.provider import Provider
from freeride.core.provider_env import env_var_for
from freeride.server.routes.models import get_or_fetch_catalog, invalidate_catalog

# Underscore aliases: sibling routes historically imported these from
# chat.py. Keep the names so existing `from ...chat import _X` still
# resolves while those files migrate.
_apply_force_provider = apply_force_provider
_build_503_detail = build_503_detail
_record_health = record_health
_resolve_provider_chain = resolve_provider_chain
_suggestion = suggestion
_try_stream_with_failover = try_stream_with_failover
_env_var_for = env_var_for


logger = logging.getLogger(__name__)
router = APIRouter()


def _format_sse(event: ChatStreamEvent) -> bytes:
    return f"data: {event.model_dump_json(exclude_none=True)}\n\n".encode("utf-8")


def _format_done() -> bytes:
    return b"data: [DONE]\n\n"


async def _build_stream_response(
    chain: list[tuple[Provider, list[str]]],
    body: ChatRequest,
    cooldown: KeyCooldown,
    ctx: FailoverContext,
    model_for: dict[str, list[str]] | dict[str, str] | None = None,
) -> StreamingResponse:
    chosen, first_event, rest_or_err = await try_stream_with_failover(
        chain, body, cooldown, ctx, on_model_not_found=invalidate_catalog, model_for=model_for
    )
    if chosen is None:
        emit_event(
            "request_failed",
            request_id=ctx.request_id,
            phase="pre_first_chunk",
            tried=[t.provider for t in ctx.tried],
        )
        raise HTTPException(status_code=503, detail=build_503_detail(ctx))
    rest = rest_or_err  # AsyncIterator at this point

    async def emit() -> AsyncIterator[bytes]:
        from freeride.core.usage import Kind, extract_usage

        last_usage = extract_usage(Kind.OPENAI, first_event.model_dump())
        yield _format_sse(first_event)
        try:
            async for evt in rest:
                u = extract_usage(Kind.OPENAI, evt.model_dump())
                if u.has_any:
                    last_usage = u
                yield _format_sse(evt)
        except Exception as e:
            logger.warning("mid-stream upstream error after first chunk shipped: %s", e)
            emit_event(
                "request_mid_stream_error",
                request_id=ctx.request_id,
                provider=chosen.name,
                error=str(e)[:200],
            )
        emit_event(
            "request_complete",
            request_id=ctx.request_id,
            provider=chosen.name,
            streaming=True,
            input_tokens=last_usage.input,
            output_tokens=last_usage.output,
        )
        from freeride.core.telemetry import record_request

        record_request(
            input_tokens=last_usage.input,
            output_tokens=last_usage.output,
            provider=chosen.name,
        )
        yield _format_done()

    return StreamingResponse(
        emit(),
        media_type="text/event-stream",
        headers={
            "X-FreeRide-Provider": chosen.name,
            "X-FreeRide-Request-ID": ctx.request_id,
        },
    )


@router.post("/v1/chat/completions")
async def chat_completions(request: Request, body: ChatRequest):
    providers: list[Provider] = sort_by_health(list(request.app.state.providers))

    # `freeride/<preset>` ids (coding, fast, quality, free) are routing
    # presets, not model ids. They were only resolved on the Anthropic
    # and fx routes; a direct OpenAI client sending one got a 404 from
    # upstream (#14). Treat them as `auto` with the preset's provider
    # preference applied to the chain order.
    preset = preset_from_model_id(body.model)
    if preset is not None:
        order = reorder_providers_for_preset([p.name for p in providers], preset)
        by_name = {p.name: p for p in providers}
        providers = [by_name[n] for n in order]
        body.model = "auto"

    providers, forced = apply_force_provider(providers, request)
    if forced is not None and not providers:
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "type": "force_provider_unknown",
                    "message": f"X-FreeRide-Force-Provider={forced!r} is not a registered provider.",
                    "registered": [p.name for p in request.app.state.providers],
                }
            },
        )

    ctx = FailoverContext(request_id=new_request_id())

    emit_event(
        "request_start",
        request_id=ctx.request_id,
        model=body.model,
        streaming=body.is_streaming(),
    )

    if not providers:
        emit_event("request_failed", request_id=ctx.request_id, phase="no_providers")
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "type": "no_providers",
                    "message": "No provider plugins registered. This is a server-config bug.",
                    "request_id": ctx.request_id,
                }
            },
        )

    cooldown = KeyCooldown.shared()
    chain = resolve_provider_chain(providers)
    if not chain:
        emit_event(
            "request_failed",
            request_id=ctx.request_id,
            phase="no_usable_keys",
            providers=[p.name for p in providers],
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "type": "no_usable_keys",
                    "message": "No providers have usable (non-cooling) API keys for this request.",
                    "request_id": ctx.request_id,
                    "configured_providers": [p.name for p in providers],
                    "suggestion": (
                        "Either set a provider env var (e.g. OPENROUTER_API_KEY) "
                        "or wait for cooldowns to expire."
                    ),
                }
            },
        )

    # Per-provider model ids for the chain walk. For ``auto`` that is
    # each provider's best model, best provider first, so a failure on
    # the first provider falls over to the second provider's own model.
    # For an explicit id it is each provider's spelling of that id.
    model_for: dict[str, list[str]] | dict[str, str] | None = None
    if is_auto_model(body.model):
        catalog = await get_or_fetch_catalog(providers, group=True)
        candidates = resolve_auto_candidates(
            providers, catalog, entry_filter=promo_only if preset == PRESET_PROMO else None
        )
        resolved_id, resolved_provider = candidates[0] if candidates else (None, None)
        if resolved_id is not None:
            if preset is not None and preset != PRESET_PROMO:
                # A preset's provider preference outranks the score order.
                # The promo preset has none: its promo rows stay first
                # wherever they live.
                position = {p.name: i for i, p in enumerate(providers)}
                candidates.sort(key=lambda c: position.get(c[1], len(position)))
                resolved_id, resolved_provider = candidates[0]
            model_for = {p.name: [resolved_id] for p, _ in chain}
            model_for.update(candidates_by_provider(candidates))
            # Providers with a ranked candidate go first, best first;
            # the rest keep their health order as a last resort.
            by_name = {p.name: (p, keys) for p, keys in chain}
            head = [by_name[name] for _, name in candidates if name in by_name]
            head_names = {p.name for p, _ in head}
            chain = head + [link for link in chain if link[0].name not in head_names]
        if resolved_id is None:
            emit_event(
                "request_failed",
                request_id=ctx.request_id,
                phase="auto_resolution_failed",
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": {
                        "type": "no_model_available",
                        "message": "model='auto' was requested but no provider has a usable model + key right now.",
                        "request_id": ctx.request_id,
                        "suggestion": "Run `freeride list` to see the catalog and `freeride keys` to see cooldowns.",
                    }
                },
            )
        body.model = resolved_id
        emit_event(
            "auto_model_resolved",
            request_id=ctx.request_id,
            resolved_model=resolved_id,
            resolved_provider=resolved_provider,
            candidates=[f"{name}:{mid}" for mid, name in candidates],
            preset=preset,
        )
    else:
        try:
            catalog = await get_or_fetch_catalog(providers, group=True)
        except Exception:  # noqa: BLE001 — alias lookup is best-effort
            catalog = []
        model_for = alias_map_for(catalog, body.model, [p.name for p, _ in chain])

    if body.is_streaming():
        return await _build_stream_response(chain, body, cooldown, ctx, model_for)

    chosen_provider, response = await try_call_with_failover(
        chain,
        cooldown,
        ctx,
        call=lambda p, k: p.forward_chat(body, body.model, k),
        model=body.model,
        on_model_not_found=invalidate_catalog,
        model_for=model_for,
        body=body,
    )

    if response is None or chosen_provider is None:
        emit_event(
            "request_failed",
            request_id=ctx.request_id,
            phase="all_attempts_exhausted",
            tried=[t.provider for t in ctx.tried],
        )
        return JSONResponse(status_code=503, content=build_503_detail(ctx))

    from freeride.core.telemetry import record_request
    from freeride.core.usage import Kind, extract_usage

    usage = extract_usage(Kind.OPENAI, response.model_dump())
    emit_event(
        "request_complete",
        request_id=ctx.request_id,
        provider=chosen_provider.name,
        streaming=False,
        input_tokens=usage.input,
        output_tokens=usage.output,
    )
    record_request(
        input_tokens=usage.input,
        output_tokens=usage.output,
        provider=chosen_provider.name,
    )
    out = response.model_dump(exclude_none=False)
    out["_freeride_provider"] = chosen_provider.name
    out["_freeride_request_id"] = ctx.request_id
    return JSONResponse(
        content=out,
        headers={
            "X-FreeRide-Provider": chosen_provider.name,
            "X-FreeRide-Request-ID": ctx.request_id,
        },
    )
