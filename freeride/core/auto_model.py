"""Auto-model resolution.

Agents that don't know (or shouldn't have to know) which provider hosts
which model can pass ``"auto"`` (or an empty string / null) as the
model id. The chat route turns that into a concrete provider-specific
id by reading the catalog FreeRide already aggregates for ``GET
/v1/models``.

The resolver now ranks the catalog by a smart score (see
:mod:`freeride.core.smart_routing`) that combines failover headroom
with a soft popularity signal pulled from the public ``/v1/stats``
endpoint. If that endpoint is unreachable, the score falls back to
provider-count-only — which is exactly the old naïve behavior, so
smart routing is a strict superset, never a hard dependency.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable

from freeride.core.cooldown import KeyCooldown
from freeride.core.provider_env import all_keys_for
from freeride.core.smart_routing import fetch_leaderboard, rank_catalog

if TYPE_CHECKING:
    from freeride.core.provider import Provider


logger = logging.getLogger(__name__)


_AUTO_SENTINELS = frozenset({"", "auto", "freeride/auto", "default"})


def is_auto_model(model: str | None) -> bool:
    """True when the request asked us to choose."""
    if model is None:
        return True
    return model.strip().lower() in _AUTO_SENTINELS


def _provider_keys(provider_name: str) -> list[str]:
    return all_keys_for(provider_name)


def _available_provider_names(providers: list[Provider]) -> set[str]:
    """Names of providers that have at least one usable, non-cooled key."""
    cd = KeyCooldown.shared()
    out: set[str] = set()
    for p in providers:
        keys = _provider_keys(p.name)
        if not keys:
            continue
        if cd.available_keys(p.name, keys):
            out.add(p.name)
    return out


def resolve_auto_model(
    providers: list[Provider],
    catalog: list[dict[str, Any]] | None,
    *,
    leaderboard: dict[str, int] | None = None,
    health_cache: dict[str, Any] | None = None,
    entry_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[str | None, str | None]:
    """Pick (model_id, provider_name) for an ``auto`` request.

    ``catalog`` is the aggregated list returned by
    :func:`freeride.server.routes.models.get_or_fetch_catalog`. Callers
    pass an empty list (not None) to signal "no catalog yet" so the
    resolver short-circuits cleanly without trying to iterate.

    Ranking uses :func:`freeride.core.smart_routing.rank_catalog`,
    which scores each entry by failover headroom + a soft global
    popularity signal pulled from the public ``/v1/stats`` endpoint,
    and (when ``health_cache`` is non-empty) a per-(provider,model)
    runtime-health filter populated by ``freeride audit-models``.

    Pass ``leaderboard=`` and ``health_cache=`` explicitly only in
    tests where you want deterministic inputs — production callers
    can pass ``None`` and get the cache-loaded defaults.
    """
    if not catalog:
        logger.info("auto-model: catalog empty, cannot resolve")
        return None, None

    available = _available_provider_names(providers)
    if not available:
        logger.info("auto-model: no providers have usable keys right now")
        return None, None

    if leaderboard is None:
        leaderboard = fetch_leaderboard()

    if health_cache is None:
        from freeride.core.model_health import load_cache

        health_cache = load_cache()  # may be {} — that's fine, equivalent to no filter

    candidates = resolve_auto_candidates(
        providers,
        catalog,
        leaderboard=leaderboard,
        health_cache=health_cache,
        per_provider=1,
        entry_filter=entry_filter,
    )
    if not candidates:
        return None, None
    return candidates[0]


DEFAULT_CANDIDATES_PER_PROVIDER = 3


def resolve_auto_candidates(
    providers: list[Provider],
    catalog: list[dict[str, Any]] | None,
    *,
    leaderboard: dict[str, int] | None = None,
    health_cache: dict[str, Any] | None = None,
    per_provider: int = DEFAULT_CANDIDATES_PER_PROVIDER,
    entry_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> list[tuple[str, str]]:
    """Ranked ``[(model_id, provider_name), ...]`` for an ``auto`` request:
    up to ``per_provider`` models on **each** available provider, in
    rank order (so the first entry is the overall best).

    This is what lets the failover chain switch providers for real. A
    single pick carried across the chain fails everywhere but its own
    provider (the others answer model-not-found); a per-provider
    candidate means the second provider is asked for *its* best model.
    Each ``model_id`` is already the picked provider's own spelling
    (``provider_ids`` on grouped entries).
    """
    if not catalog:
        logger.info("auto-model: catalog empty, cannot resolve")
        return []

    available = _available_provider_names(providers)
    if not available:
        logger.info("auto-model: no providers have usable keys right now")
        return []

    if leaderboard is None:
        leaderboard = fetch_leaderboard()

    if health_cache is None:
        from freeride.core.model_health import load_cache

        health_cache = load_cache()  # may be {} — that's fine, equivalent to no filter

    ranked = rank_catalog(
        catalog,
        available,
        leaderboard,
        health_cache=health_cache or None,
    )
    if entry_filter is not None:
        # A preset that narrows the catalog (freeride/promo) puts the
        # matching rows first but keeps the rest behind them: the primary
        # pick is a promo, and every other provider in the chain still
        # falls over to its own best model instead of being asked for a
        # model it never listed. When nothing matches today the order is
        # simply the full ranking, never a 503.
        narrowed = [t for t in ranked if entry_filter(t[0])]
        if narrowed:
            ranked = narrowed + [t for t in ranked if not entry_filter(t[0])]
        else:
            logger.info("auto-model: entry filter matched nothing; using the full ranking")
    if not ranked:
        logger.info(
            "auto-model: catalog has %d entries but none overlap with available "
            "providers %s",
            len(catalog),
            sorted(available),
        )
        return []

    # A slow provider costs every request its first-byte wait before the
    # chain moves on, so recent p50 latency is part of the order: 10 s of
    # p50 outweighs one provider of failover headroom.
    from freeride.core.health import ProviderHealth

    health = ProviderHealth.instance()

    def latency_penalty(provider_name: str) -> float:
        try:
            return float(health.stats(provider_name).get("p50_ms", 0) or 0) / 1000.0
        except Exception:  # noqa: BLE001
            return 0.0

    scored: list[tuple[int, float, str, str]] = []
    taken: dict[str, int] = {}
    for entry, intersect, score in ranked:
        provider_ids = entry.get("provider_ids") or {}
        for provider_name in intersect:
            if taken.get(provider_name, 0) >= per_provider:
                continue
            own_id = provider_ids.get(provider_name, entry["id"])
            if health_cache:
                from freeride.core.model_health import is_model_known_broken

                # Failures are recorded under the id the provider was
                # actually sent (its own spelling), which is not always
                # the group's primary id: OpenRouter lists
                # ``google/gemma-4-31b-it:free`` and NIM
                # ``google/gemma-4-31b-it``. Check both.
                if is_model_known_broken(provider_name, own_id, cache=health_cache) or (
                    own_id != entry["id"] and is_model_known_broken(provider_name, entry["id"], cache=health_cache)
                ):
                    continue
            taken[provider_name] = taken.get(provider_name, 0) + 1
            # Rows the entry filter selected (the promo lane) outrank every
            # other row whatever their score; score orders within a tier.
            tier = 0 if entry_filter is not None and entry_filter(entry) else 1
            scored.append((tier, score - latency_penalty(provider_name), own_id, provider_name))
    scored.sort(key=lambda t: (t[0], -t[1]))
    out: list[tuple[str, str]] = [(mid, name) for _, _, mid, name in scored]
    if out:
        logger.debug(
            "auto-model: %d candidates, leading with %s via %s",
            len(out),
            out[0][0],
            out[0][1],
        )
    return out


def alias_map_for(
    catalog: list[dict[str, Any]] | None,
    model_id: str,
    provider_names: list[str],
) -> dict[str, str]:
    """How each provider spells an explicitly requested model.

    Looks the id up in the grouped catalog (primary id or alias) and
    returns ``{provider: that provider's id}`` for every name in
    ``provider_names``; providers the catalog does not list for this
    model get the literal id, which keeps the pre-existing behaviour
    (they answer model-not-found and the chain moves on).
    """
    out = {name: model_id for name in provider_names}
    for entry in catalog or []:
        ids = {entry.get("id", "")} | set(entry.get("aliases") or [])
        if model_id not in ids:
            continue
        for name, pid in (entry.get("provider_ids") or {}).items():
            if name in out:
                out[name] = pid
        break
    return out


def candidates_by_provider(candidates: list[tuple[str, str]]) -> dict[str, list[str]]:
    """``{provider: [model, ...]}`` in candidate order, for the failover
    loops' ``model_for``."""
    out: dict[str, list[str]] = {}
    for mid, name in candidates:
        bucket = out.setdefault(name, [])
        if mid not in bucket:
            bucket.append(mid)
    return out
