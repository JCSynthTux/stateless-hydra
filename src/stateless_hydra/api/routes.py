"""HTTP API routes: the Newznab-compatible endpoint and operational probes.

The public surface mirrors nzbhydra2's external API:

* ``GET /api`` dispatches on the ``t`` query parameter (``caps``, ``search``,
  ``tvsearch``, ``movie``, ``music``, ``book``, ``details``, ``getnzb``, and the
  standard newznab ``get`` alias for downloads);
* ``GET /healthz`` is a dependency-free liveness probe;
* ``GET /readyz`` reports Redis connectivity for the readiness probe;
* ``GET /metrics`` exposes Prometheus metrics without authentication.

Everything in this module operates on ``request.app.state`` (populated by
:func:`stateless_hydra.main.create_app`); there is no global mutable state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from ..cache import QueryCache, cache_key_for
from ..config import IndexerConfig
from ..indexer_client import IndexerClient, IndexerError, origin_of
from ..limits import LimitKind
from ..metrics import Metrics
from ..newznab import (
    NewznabError,
    ParsedRss,
    ResultItem,
    canonical_query,
    compose_guid,
    parse_indexer_rss,
    parse_upstream_error,
    render_caps,
    render_error,
    render_results,
    split_guid,
)
from ..tokens import sign, verify

logger = logging.getLogger(__name__)

router = APIRouter()

XML_MEDIA_TYPE = "application/xml"
JSON_MEDIA_TYPE = "application/json"

_CAPS_SEARCH_TYPES = ["search", "tvsearch", "movie", "music", "book"]
_SEARCH_FUNCTIONS = frozenset({"search", "tvsearch", "movie", "music", "book"})
# ``get`` is the standard newznab download function; ``getnzb`` is nzbhydra2's
# own spelling. Both route to the same handler.
_KNOWN_FUNCTIONS = _SEARCH_FUNCTIONS | {"caps", "details", "getnzb", "get"}

# Query parameters interpreted by the proxy itself and never forwarded upstream.
_CONTROL_PARAMS = frozenset({"t", "apikey", "o", "offset", "limit", "indexer"})

# A search is only meaningful with at least one of these.
_SEARCH_PARAMS = (
    "q",
    "imdbid",
    "tmdbid",
    "tvdbid",
    "rid",
    "season",
    "ep",
    "artist",
    "album",
    "track",
    "label",
    "year",
    "author",
    "title",
    "genre",
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Client-facing NZB downloads are addressed by an opaque token, never by the
# upstream URL: that URL may embed an indexer API key (e.g. drunkenSlug's
# ``r=`` parameter). The token encrypts the original upstream guid with a
# deterministic, keyed construction and authenticates it with an HMAC tag (see
# :mod:`stateless_hydra.tokens`), so the guid plaintext never appears in the
# response, repeat renders are byte-identical, the signing key never appears in
# a token, and no per-request state is written. Legacy v0.4.5-era tokens stored
# their resolved URL in Redis for two weeks; those are still resolved from
# Redis until they expire.
_NZB_TOKEN_PREFIX = "stateless_hydra:nzb"


def _nzb_token_key(token: str) -> str:
    """Redis key holding the upstream URL for a client-facing download token."""
    return f"{_NZB_TOKEN_PREFIX}:{token}"


def _derive_download_url(owner: IndexerConfig, client: IndexerClient, original_guid: str) -> str:
    """Derive the upstream download URL for an item at search time.

    A URL-shaped guid is the download itself (altHUB-style .nzb URLs, and
    nZEDb indexers whose permalink ``<link>`` is the .nzb URL) and is fetched
    directly, unless the indexer opts into a rebuild. Everything else is
    rebuilt through the indexer's configured ``downloadFunction``.
    """
    if not owner.force_getnzb_rebuild and original_guid.startswith(("http://", "https://")):
        return original_guid
    return client.build_url({"t": owner.download_function, "id": original_guid})


def _decode_nzb_token(raw: str | bytes | None) -> dict[str, Any] | None:
    """Decode a stored token payload, returning ``None`` when absent/corrupt."""
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _nzb_filename(token: str) -> str:
    """A header-safe filename stem for a download token.

    Normal tokens are urlsafe and pass through unchanged. Legacy URL-shaped
    guids are client-supplied, so only their final path segment is used and
    unsafe characters are replaced, preventing Content-Disposition injection.
    """
    candidate = token.rstrip("/").rsplit("/", 1)[-1]
    safe = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in candidate)
    return safe or "download"


def _render(payload: str | dict[str, Any], o: str) -> Response:
    """Render a protocol document as XML (default) or JSON."""
    if o == "json":
        return JSONResponse(content=payload, media_type=JSON_MEDIA_TYPE)
    return Response(content=payload, media_type=XML_MEDIA_TYPE)


def _parse_non_negative(value: str, name: str) -> int:
    """Parse an ``offset``/``limit`` value, mapping failures to error 201."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise NewznabError(201, f"Incorrect parameter: {name}") from None
    if parsed < 0:
        raise NewznabError(201, f"Incorrect parameter: {name}")
    return parsed


def _normalize_imdb_id(value: str) -> str:
    """Return the numeric IMDb id, dropping a leading ``tt``.

    Newznab's movie-search spec documents ``imdbid`` in its numeric form
    (``imdbid=0058935``), but clients such as Radarr/Sonarr and AIOStreams send
    the canonical ``tt0058935`` form. nZEDb-based indexers (miatrix among them)
    compare the value verbatim against their numeric column, so a ``tt``-prefixed
    id matches nothing and they answer with an empty feed. nzbhydra2 strips the
    prefix before forwarding (``Newznab.extendQueryUrlWithSearchIds``); do the
    same here so ID-based movie searches return their results.
    """
    stripped = value.strip()
    if stripped[:2].lower() == "tt":
        return stripped[2:]
    return stripped


def _pub_date_key(pair: tuple[str, ResultItem]) -> datetime:
    """Sort key: parsed RFC 2822 pubDate, or the epoch when unparseable."""
    try:
        parsed = parsedate_to_datetime(pair[1].pub_date)
    except (TypeError, ValueError):
        return _EPOCH
    if parsed is None:
        return _EPOCH
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _dedupe_by_title(
    ordered: list[tuple[str, ResultItem]],
) -> list[tuple[str, ResultItem]]:
    """Drop later duplicates sharing a non-empty title (case-insensitive).

    Items with an empty title are always kept: an empty title carries no
    identity, so collapsing them would silently discard unrelated results.
    """
    seen: set[str] = set()
    deduped: list[tuple[str, ResultItem]] = []
    for pair in ordered:
        title = (pair[1].title or "").strip().lower()
        if not title:
            deduped.append(pair)
            continue
        if title in seen:
            continue
        seen.add(title)
        deduped.append(pair)
    return deduped


def _sanitized_params(params: Mapping[str, str]) -> dict[str, str]:
    """Return query parameters safe for a DEBUG log line.

    ``apikey`` is dropped outright, and a composed/legacy ``id`` is reduced to
    its indexer prefix: a URL-shaped legacy guid may embed an upstream indexer
    API key in its query string.
    """
    safe: dict[str, str] = {}
    for key, value in params.items():
        lowered = key.lower()
        if lowered == "apikey":
            continue
        if lowered == "id":
            prefix, sep, _ = value.partition(":")
            safe[key] = f"{prefix}:REDACTED" if sep else "REDACTED"
            continue
        safe[key] = value
    return safe


def _indexer_outcome_summary(name: str, outcome: IndexerSearchResult) -> str:
    """One compact per-indexer outcome fragment for the search DEBUG log."""
    if outcome.obtained:
        status = "ok"
    elif outcome.limit_skipped:
        status = "limit-skipped"
    elif outcome.error_skipped:
        status = "error-skipped"
    else:
        status = "unsupported"
    if outcome.cache_hit is None:
        cache = "-"
    else:
        cache = "hit" if outcome.cache_hit else "miss"
    total = f" total={outcome.total}" if outcome.total is not None else ""
    return f"{name}->{status} items={len(outcome.items)} cache={cache}{total}"


def _enabled_owner(request: Request, indexer_name: str) -> bool:
    """Whether ``indexer_name`` exists and is enabled.

    Clients are built for every configured indexer (so configuration errors
    surface at startup), which means ``app.state.clients`` alone would allow a
    composed guid to reach a disabled indexer. Details/getnzb must therefore
    check the owning :class:`IndexerConfig` as well.
    """
    indexer = request.app.state.indexers.get(indexer_name)
    return indexer is not None and indexer.enabled


def _download_url(request: Request, composed_guid: str) -> str:
    """Build this proxy's ``getnzb`` URL for a composed guid.

    The URL points at our own ``/api`` endpoint so downloads flow back through
    the limit tracker and indexer routing, matching nzbhydra2 (which advertises
    its own download link in each item). The caller's API key is carried in the
    query string because clients fetch the enclosure URL verbatim and would not
    otherwise authenticate. It is the caller's own credential, never an indexer
    key.

    The base comes from the configured ``public_base_url`` when set; otherwise
    it is derived from the request's ``Host`` header (``request.base_url``).
    The configured value is preferred behind an ingress/caching intermediary,
    where a client-supplied Host must not be able to steer the advertised link.

    The function is advertised as the standard newznab ``t=get`` (with the
    release identity in ``id``) rather than ``t=getnzb``. AIOStreams identifies
    an NZB by hashing its URL: its ``hashNzbUrl`` knows the ``/api?t=get&id=...``
    shape and keeps ``t`` and ``id``, but does not know ``t=getnzb``, so it falls
    back to stripping the whole query. Every item then hashed to the same
    ``/api`` value, collapsing all results into one release (wrong file
    selection and deduplication). ``get`` keeps each item's identity in the
    canonical hash; ``getnzb`` remains accepted server-side for older clients.
    """
    base = request.app.state.settings.public_base_url or str(request.base_url).rstrip("/")
    apikey = request.query_params.get("apikey", "")
    query = urlencode({"t": "get", "id": composed_guid, "apikey": apikey})
    return f"{base}{request.url.path}?{query}"


async def _update_limit_gauge(request: Request, indexer: str, kind: LimitKind) -> None:
    """Refresh the ``limit_remaining`` gauge from the current budget status."""
    status = await request.app.state.limits.status(indexer, kind)
    if status.remaining is not None:
        request.app.state.metrics.set_limit_remaining(indexer, kind.value, status.remaining)


@dataclass
class IndexerSearchResult:
    """Outcome of querying a single indexer for one search.

    A per-indexer coroutine returns one of these instead of mutating shared
    accumulators, so the queries can run concurrently without touching shared
    state; the caller merges them in configuration order afterwards.
    """

    items: list[ResultItem] = field(default_factory=list)
    obtained: bool = False
    limit_skipped: bool = False
    error_skipped: bool = False
    # Upstream channel-level ``newznab:response`` total, carried through so the
    # aggregated response can report the sum of upstream totals rather than the
    # number of items fetched. ``None`` when the indexer omitted it.
    total: int | None = None
    # Diagnostic only: whether the first upstream request was a cache hit.
    # ``None`` when the indexer was never queried (function unsupported).
    cache_hit: bool | None = None


@dataclass
class _UpstreamFetch:
    """Outcome of one cache-aware upstream request for a single indexer."""

    parsed: ParsedRss | None = None
    limit_skipped: bool = False
    error_skipped: bool = False
    cache_hit: bool | None = None


async def _fetch_indexer_response(
    request: Request,
    name: str,
    params: dict[str, str],
    cache_ttl: int,
) -> _UpstreamFetch:
    """Fetch one indexer query, honouring the cache, its API-hit budget and errors.

    Shared by the first (window) request and the optional second (deep-page)
    request a single indexer may issue. Neither mutates shared state, so callers
    may run this concurrently across indexers. The second request is an
    additional API hit and is accounted against the same per-indexer budget,
    exactly like the first.

    The caller's per-client envelope is charged *before* the indexer's own
    budget: a client that is out of its daily share is skipped without
    consuming the indexer budget its peers still draw from. When the indexer
    budget is the one that refuses, the client's unit is refunded: its envelope
    counts upstream hits that actually happened, not denied attempts.
    """
    app = request.app
    metrics = app.state.metrics
    client = app.state.clients[name]
    key = cache_key_for(canonical_query(params))

    cached = await app.state.cache.get(name, key)
    if cached is not None:
        parsed = _parse_or_none(name, cached, metrics)
        if parsed is not None:
            metrics.inc_cache_hit(name)
            logger.debug("indexer %s cache hit", name)
            return _UpstreamFetch(parsed=parsed, cache_hit=True)
        logger.debug("indexer %s cache entry corrupt; refetching", name)
        # A corrupt cached body must not be re-served (and re-fail) until its
        # TTL expires: drop it and fall through to a fresh upstream fetch.
        await _delete_cached(name, key, app.state.cache)

    metrics.inc_cache_miss(name)
    logger.debug("indexer %s cache miss", name)
    client_allowed = await app.state.limits.consume_for_client(
        request.state.apikey,
        LimitKind.API,
        app.state.settings.per_client_api_hit_limit,
    )
    if not client_allowed:
        metrics.inc_limit_reached(name, LimitKind.API.value)
        logger.debug("indexer %s skipped: client api hit limit reached", name)
        return _UpstreamFetch(limit_skipped=True, cache_hit=False)

    allowed = await app.state.limits.consume(name, LimitKind.API)
    await _update_limit_gauge(request, name, LimitKind.API)
    if not allowed:
        # No upstream API hit happened, so give the client's envelope its unit
        # back: the envelope counts successful hits, not denials by the shared
        # per-indexer budget.
        await app.state.limits.refund_for_client(
            request.state.apikey,
            LimitKind.API,
            app.state.settings.per_client_api_hit_limit,
        )
        metrics.inc_limit_reached(name, LimitKind.API.value)
        logger.debug("indexer %s skipped: indexer api hit limit reached", name)
        return _UpstreamFetch(limit_skipped=True, cache_hit=False)

    metrics.inc_api_hit(name)
    try:
        text = await client.search(params)
    except IndexerError as exc:
        logger.warning(
            "indexer %s search failed: %s: %s",
            name,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        metrics.inc_error(name)
        return _UpstreamFetch(error_skipped=True, cache_hit=False)

    # Parse before caching: a malformed response must not be cached and
    # re-served as a permanent error on every subsequent search.
    parsed = _parse_or_none(name, text, metrics)
    if parsed is None:
        return _UpstreamFetch(error_skipped=True, cache_hit=False)
    # A cache write failure (Redis outage, OOM, ...) must not turn a successful
    # upstream response into an error: the results are still valid to serve.
    try:
        await app.state.cache.set(name, key, text, cache_ttl)
    except Exception:
        logger.warning("indexer %s cache write failed", name, exc_info=True)
    return _UpstreamFetch(parsed=parsed, cache_hit=False)


async def _delete_cached(name: str, key: str, cache: QueryCache) -> None:
    """Best-effort removal of a poisoned cache entry; failures are only logged."""
    try:
        await cache.delete(name, key)
    except Exception:
        logger.warning("indexer %s cache delete failed", name, exc_info=True)


async def _query_indexer(
    request: Request,
    indexer: IndexerConfig,
    function: str,
    forwarded: dict[str, str],
    limit: int,
    offset: int,
) -> IndexerSearchResult:
    """Query one indexer, honouring the cache, its API-hit budget and errors.

    The result is self-contained (no shared state is written), so callers may
    run this concurrently for every eligible indexer.

    The first request fetches the indexer's window (``indexer_limit`` items from
    offset 0). When the client's page reaches past that window
    (``offset + limit > indexer_limit``), a second upstream request is issued
    starting exactly where the first window ends (upstream ``offset =
    indexer_limit``) and fetching just enough further items to cover the client's
    page. Starting the second window at the first's end keeps the per-indexer
    coverage contiguous, so there is no gap and no overlap between the two
    responses. The second request uses its own cache key, derived from its own
    params (including the offset), while sharing the same per-indexer cache store
    and API-hit budget accounting as the first. A failure or budget skip on it
    leaves the first request's results intact rather than failing the whole
    indexer.
    """
    app = request.app
    name = indexer.name
    client = app.state.clients[name]

    if client.supports(function):
        effective = function
    elif client.supports("search"):
        effective = "search"
        logger.debug(
            "indexer=%s function=%s -> %s (not in searchTypes)",
            name,
            function,
            effective,
        )
    else:
        return IndexerSearchResult()

    indexer_limit = min(limit or 100, app.state.settings.max_results_per_indexer)
    params = {**forwarded, "t": effective, "limit": str(indexer_limit)}
    # Apply the indexer's configured categories when the client did not ask for
    # specific ones. The field is documented as "None -> all"; without this the
    # per-indexer ``categories`` setting was parsed but never sent upstream.
    if indexer.categories and "cat" not in params:
        params["cat"] = ",".join(str(category) for category in indexer.categories)

    first = await _fetch_indexer_response(request, name, params, indexer.cache_ttl_seconds)
    if first.parsed is None:
        return IndexerSearchResult(
            limit_skipped=first.limit_skipped,
            error_skipped=first.error_skipped,
            cache_hit=first.cache_hit,
        )

    parsed = first.parsed
    items = list(parsed.items)
    total = parsed.total

    # A first response shorter than the window means the indexer has no results
    # beyond it, so there is no point issuing (and paying for) a second request.
    if (
        offset > 0
        and indexer_limit > 0
        and offset + limit > indexer_limit
        and len(items) >= indexer_limit
    ):
        # The second window starts where the first ended, so the two responses
        # are contiguous. Its size is only what the client's page still needs
        # beyond the first window, capped at the per-indexer maximum.
        page_limit = min(offset + limit - indexer_limit, app.state.settings.max_results_per_indexer)
        page_params = {**params, "offset": str(indexer_limit), "limit": str(page_limit)}
        second = await _fetch_indexer_response(
            request, name, page_params, indexer.cache_ttl_seconds
        )
        if second.parsed is not None:
            items.extend(second.parsed.items)
            # The first response describes the full result set; only fall back to
            # the second when the first omitted the channel-level total.
            if total is None:
                total = second.parsed.total

    return IndexerSearchResult(
        items=items,
        obtained=True,
        total=total,
        cache_hit=first.cache_hit,
    )


async def _run_indexer_searches(
    indexers: Sequence[IndexerConfig],
    query_fn: Callable[[IndexerConfig], Awaitable[IndexerSearchResult]],
) -> list[IndexerSearchResult]:
    """Run every indexer query concurrently, preserving input order.

    ``asyncio.gather`` returns results in the order its awaitables were passed,
    regardless of completion order, so merging them in configuration order
    keeps the aggregated response deterministic. Each ``query_fn`` call must be
    self-contained: per-indexer work returns its own result rather than
    appending to a shared accumulator.
    """
    return list(await asyncio.gather(*(query_fn(indexer) for indexer in indexers)))


async def _query_indexers(
    request: Request,
    function: str,
    forwarded: dict[str, str],
    limit: int,
    offset: int,
    filter_name: str | None,
) -> tuple[
    list[tuple[str, ResultItem]],
    bool,
    int,
    int,
    int | None,
    list[tuple[str, IndexerSearchResult]],
]:
    """Fan out a search across eligible indexers concurrently and collect items.

    Returns ``(merged, results_obtained, limit_skips, error_skips,
    upstream_total, named_outcomes)``. All eligible indexers are queried in
    parallel; results are merged in configuration order so the final response
    is byte-for-byte deterministic. ``upstream_total`` is the sum of the
    channel-level ``total`` values reported by successful indexers, or ``None``
    when none reported one (so the caller can fall back to the fetched item
    count). ``named_outcomes`` pairs each queried indexer's name with its
    outcome for the caller's DEBUG summary. The client's ``offset`` is threaded
    through so each indexer can fetch a second page.
    """
    app = request.app

    eligible = [
        indexer
        for name, indexer in app.state.indexers.items()
        if indexer.enabled and (filter_name is None or name == filter_name)
    ]

    outcomes = await _run_indexer_searches(
        eligible,
        lambda indexer: _query_indexer(request, indexer, function, forwarded, limit, offset),
    )

    merged: list[tuple[str, ResultItem]] = []
    results_obtained = False
    limit_skips = 0
    error_skips = 0
    # Merge in configuration order (gather preserves it) before the downstream
    # pubDate sort, matching the previous sequential fan-out exactly.
    named_outcomes: list[tuple[str, IndexerSearchResult]] = []
    for indexer, outcome in zip(eligible, outcomes, strict=True):
        named_outcomes.append((indexer.name, outcome))
        merged.extend((indexer.name, item) for item in outcome.items)
        results_obtained = results_obtained or outcome.obtained
        limit_skips += outcome.limit_skipped
        error_skips += outcome.error_skipped

    totals = [outcome.total for outcome in outcomes if outcome.total is not None]
    upstream_total = sum(totals) if totals else None
    return merged, results_obtained, limit_skips, error_skips, upstream_total, named_outcomes


def _parse_or_none(name: str, text: str, metrics: Metrics) -> ParsedRss | None:
    """Parse an indexer feed, counting and swallowing malformed responses.

    Indexers frequently answer a *search* with HTTP 200 and a Newznab
    ``<error code=... description=.../>`` body (nZEDb returns HTTP 200 for every
    failure). Such a body has no ``<channel>`` and would otherwise parse as a
    perfectly valid empty feed -- a silent zero-result that is indistinguishable
    from "no matches". Detect it here so the indexer is skipped, an error is
    logged and counted, and the empty-result logic (900/910) sees the failure.
    """
    upstream_error = parse_upstream_error(text)
    if upstream_error is not None:
        code, description = upstream_error
        logger.warning(
            "indexer %s returned upstream error %s: %s",
            name,
            code,
            description or "no description",
        )
        metrics.inc_error(name)
        return None
    try:
        return parse_indexer_rss(text)
    except ValueError:
        logger.warning("indexer %s returned malformed RSS", name, exc_info=True)
        metrics.inc_error(name)
        return None


async def _handle_search(request: Request, function: str, o: str) -> Response:
    query = request.query_params
    metrics = request.app.state.metrics
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "search start: function=%s params=%s",
            function,
            _sanitized_params(dict(query)),
        )

    if not any(query.get(param) for param in _SEARCH_PARAMS):
        raise NewznabError(200, "Missing query parameter q (or other search parameter)")

    offset = _parse_non_negative(query.get("offset", "0"), "offset")
    limit = _parse_non_negative(query.get("limit", "100"), "limit")

    # A zero limit asks for no results; answer immediately rather than querying
    # indexers for data that would only be sliced away.
    if limit == 0:
        metrics.inc_search(function)
        start = time.monotonic()
        try:
            return _render(render_results([], 0, 0, o), o)
        finally:
            elapsed = time.monotonic() - start
            metrics.observe_search_duration(function, elapsed)
            logger.debug(
                "search end: function=%s elapsed_ms=%.1f total=0 items=0 indexers=[]",
                function,
                elapsed * 1000,
            )
            logger.info(
                "search complete: function=%s indexers=0 succeeded=0 total=0 elapsed_ms=%.1f",
                function,
                elapsed * 1000,
            )

    forwarded: dict[str, str] = {}
    for key, value in query.multi_items():
        if key in _CONTROL_PARAMS:
            continue
        if key not in forwarded:
            forwarded[key] = value

    # Indexers expect the numeric IMDb id; clients send the tt-prefixed form.
    if "imdbid" in forwarded:
        forwarded["imdbid"] = _normalize_imdb_id(forwarded["imdbid"])

    filter_name = query.get("indexer")

    metrics.inc_search(function)
    start = time.monotonic()
    try:
        (
            merged,
            results_obtained,
            limit_skips,
            error_skips,
            upstream_total,
            named_outcomes,
        ) = await _query_indexers(request, function, forwarded, limit, offset, filter_name)
    finally:
        metrics.observe_search_duration(function, time.monotonic() - start)

    elapsed = time.monotonic() - start

    def _log_search_end(total: int) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "search end: function=%s elapsed_ms=%.1f total=%s items=%d limit_skips=%d "
                "error_skips=%d indexers=[%s]",
                function,
                elapsed * 1000,
                total,
                len(merged),
                limit_skips,
                error_skips,
                ", ".join(
                    _indexer_outcome_summary(name, outcome) for name, outcome in named_outcomes
                ),
            )
        if logger.isEnabledFor(logging.INFO):
            queried = sum(1 for _, outcome in named_outcomes if outcome.cache_hit is not None)
            succeeded = sum(1 for _, outcome in named_outcomes if outcome.obtained)
            logger.info(
                "search complete: function=%s indexers=%d succeeded=%d total=%s elapsed_ms=%.1f",
                function,
                queried,
                succeeded,
                total,
                elapsed * 1000,
            )

    if not results_obtained:
        _log_search_end(upstream_total if upstream_total is not None else len(merged))
        if limit_skips > 0:
            raise NewznabError(910)
        if error_skips > 0:
            raise NewznabError(900, "All indexers failed")
        raise NewznabError(203, "Function not available")

    ordered = sorted(merged, key=_pub_date_key, reverse=True)
    if request.app.state.settings.dedupe_by_title:
        ordered = _dedupe_by_title(ordered)

    total = upstream_total if upstream_total is not None else len(ordered)
    _log_search_end(total)
    page = ordered[offset : offset + limit]
    items = []
    for name, item in page:
        # The token deterministically encrypts the original upstream guid; the
        # upstream URL (which may embed an indexer key) is rebuilt at download
        # time and nothing is stored. A cache-hit re-render therefore produces
        # the exact same token rather than growing Redis with a fresh key.
        token = sign(request.app.state.settings.nzb_token_signing_key, name, item.guid)
        guid = compose_guid(name, token)
        download_url = _download_url(request, guid)
        # nzbhydra2 advertises its own download link as both the item link and
        # the enclosure URL; AIOStreams (newznab) requires the enclosure to
        # build an NZB URL, and Sonarr/Radarr read <link>.
        items.append(
            item.model_copy(
                update={"guid": guid, "link": download_url, "enclosure_url": download_url}
            )
        )
    return _render(render_results(items, total, offset, o), o)


async def _handle_details(request: Request) -> Response:
    app = request.app
    metrics = app.state.metrics
    started = time.monotonic()
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "details start: function=details params=%s",
            _sanitized_params(dict(request.query_params)),
        )
    indexer_name = "-"
    outcome = "error"
    try:
        item_id = request.query_params.get("id")
        if not item_id:
            outcome = "error:missing-id"
            raise NewznabError(200, "Missing parameter: id")

        split = split_guid(item_id)
        if split is None:
            outcome = "error:invalid-guid"
            raise NewznabError(300, "No such item")
        indexer_name, original_guid = split
        if not _enabled_owner(request, indexer_name):
            outcome = "error:unknown-indexer"
            raise NewznabError(300, "No such item")
        client = app.state.clients[indexer_name]
        # Details is rebuilt against the configured host; hold any redirect to
        # that same origin so a compromised/hostile upstream cannot bounce us
        # elsewhere.
        expected_origin = origin_of(app.state.indexers[indexer_name].host)

        # Charge the caller's daily envelope before the indexer's shared budget:
        # an exhausted client is refused with 910 (the same answer as an
        # exhausted API budget) without spending a hit its peers could still
        # use. Repeated ``t=details`` calls are otherwise an unthrottled way to
        # exhaust an indexer's quota.
        client_allowed = await app.state.limits.consume_for_client(
            request.state.apikey,
            LimitKind.API,
            app.state.settings.per_client_api_hit_limit,
        )
        if not client_allowed:
            metrics.inc_limit_reached(indexer_name, LimitKind.API.value)
            outcome = "skipped:client-api-limit"
            raise NewznabError(910)

        allowed = await app.state.limits.consume(indexer_name, LimitKind.API)
        await _update_limit_gauge(request, indexer_name, LimitKind.API)
        if not allowed:
            # Refund the client unit charged above: the indexer budget refused
            # the request before any upstream hit, so the client must not pay
            # for it.
            await app.state.limits.refund_for_client(
                request.state.apikey,
                LimitKind.API,
                app.state.settings.per_client_api_hit_limit,
            )
            metrics.inc_limit_reached(indexer_name, LimitKind.API.value)
            outcome = "skipped:indexer-api-limit"
            raise NewznabError(910)
        metrics.inc_api_hit(indexer_name)

        try:
            response = await client.fetch(
                client.build_url({"t": "details", "id": original_guid}),
                expected_origin=expected_origin,
            )
        except IndexerError as exc:
            logger.warning(
                "indexer %s details failed: %s: %s",
                indexer_name,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            metrics.inc_error(indexer_name)
            outcome = f"error:{type(exc).__name__}"
            raise NewznabError(900) from None

        if response.status_code >= 400:
            outcome = f"error:status={response.status_code}"
            upstream_error = parse_upstream_error(response.content)
            if upstream_error is not None:
                outcome = f"error:upstream-code={upstream_error[0]}"
                raise NewznabError(*upstream_error)
            raise NewznabError(300 if response.status_code == 404 else 900)
        upstream_error = parse_upstream_error(response.content)
        if upstream_error is not None:
            outcome = f"error:upstream-code={upstream_error[0]}"
            raise NewznabError(*upstream_error)
        outcome = f"ok status={response.status_code} bytes={len(response.content)}"
        return Response(content=response.content, media_type=XML_MEDIA_TYPE)
    finally:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "details end: function=details indexer=%s outcome=%s elapsed_ms=%.1f",
                indexer_name,
                outcome,
                (time.monotonic() - started) * 1000,
            )


async def _handle_getnzb(request: Request) -> Response:
    app = request.app
    metrics = app.state.metrics
    started = time.monotonic()
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "getnzb start: function=getnzb params=%s",
            _sanitized_params(dict(request.query_params)),
        )
    indexer_name = "-"
    outcome = "error"
    try:
        item_id = request.query_params.get("id")
        if not item_id:
            outcome = "error:missing-id"
            raise NewznabError(200, "Missing parameter: id")

        split = split_guid(item_id)
        if split is None:
            outcome = "error:invalid-guid"
            raise NewznabError(300, "No such item")
        indexer_name, token = split
        if not _enabled_owner(request, indexer_name):
            outcome = "error:unknown-indexer"
            raise NewznabError(300, "No such item")
        owner = app.state.indexers[indexer_name]
        client = app.state.clients[indexer_name]

        if token.startswith(("http://", "https://")):
            # Backward compatibility: guids issued before download tokens
            # existed are upstream URLs (possibly carrying an indexer key).
            # They are client-supplied, so only a URL on the owning indexer's
            # own origin is honored; anything else would let any hydra API-key
            # holder turn this pod into an SSRF proxy against its in-cluster
            # network position.
            if origin_of(token) != origin_of(owner.host):
                outcome = "error:untrusted-url-guid"
                raise NewznabError(300, "No such item")
            upstream_url = token
        else:
            # New deterministic token: verify it for the indexer recovered from
            # the composed guid and rebuild the upstream URL from the recovered
            # guid. A token signed for a different indexer fails the HMAC tag,
            # so it falls through to the legacy stored-token lookup below.
            original_guid = verify(
                request.app.state.settings.nzb_token_signing_key, indexer_name, token
            )
            if original_guid is not None:
                upstream_url = _derive_download_url(owner, client, original_guid)
            else:
                # Legacy: resolve the opaque token to the upstream URL stored
                # at search time by v0.4.5-era renders, until its TTL expires.
                stored = _decode_nzb_token(await app.state.redis.get(_nzb_token_key(token)))
                if stored is None or stored.get("indexer") != indexer_name:
                    outcome = "error:unknown-token"
                    raise NewznabError(300, "No such item (download token expired or unknown)")
                upstream_url = stored.get("url")
                if not isinstance(upstream_url, str) or not upstream_url:
                    outcome = "error:unknown-token"
                    raise NewznabError(300, "No such item (download token expired or unknown)")

        # Signed tokens rebuild a URL from an HMAC-covered guid, so its origin
        # is the origin the indexer itself advertised; legacy stored URLs were
        # written by a previous render. Either way the origin is known before
        # the request, and redirects are held to it.
        expected_origin = origin_of(upstream_url)

        # Charge the caller's daily envelope before the indexer's shared
        # budget: an exhausted client is refused with 930 (the same answer as
        # an exhausted NZB budget) without spending a pull its peers could
        # still use.
        client_allowed = await app.state.limits.consume_for_client(
            request.state.apikey,
            LimitKind.NZB,
            app.state.settings.per_client_nzb_pull_limit,
        )
        if not client_allowed:
            metrics.inc_limit_reached(indexer_name, LimitKind.NZB.value)
            outcome = "skipped:client-nzb-limit"
            raise NewznabError(930)

        allowed = await app.state.limits.consume(indexer_name, LimitKind.NZB)
        await _update_limit_gauge(request, indexer_name, LimitKind.NZB)
        if not allowed:
            # Refund the client unit charged above: the indexer's pull budget
            # refused the request before any upstream hit, so it costs no
            # quota.
            await app.state.limits.refund_for_client(
                request.state.apikey,
                LimitKind.NZB,
                app.state.settings.per_client_nzb_pull_limit,
            )
            metrics.inc_limit_reached(indexer_name, LimitKind.NZB.value)
            outcome = "skipped:indexer-nzb-limit"
            raise NewznabError(930)
        metrics.inc_nzb_pull(indexer_name)

        try:
            response = await client.fetch(upstream_url, expected_origin=expected_origin)
        except IndexerError as exc:
            logger.warning(
                "indexer %s getnzb failed: %s: %s",
                indexer_name,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            metrics.inc_error(indexer_name)
            outcome = f"error:{type(exc).__name__}"
            raise NewznabError(900) from None

        # An indexer may answer 200 (or an error status) with a Newznab error
        # document instead of an NZB. Surface its code/description rather than
        # streaming the error body as a fake NZB.
        upstream_error = parse_upstream_error(response.content)
        if upstream_error is not None:
            logger.warning("indexer %s getnzb returned error %s", indexer_name, upstream_error[0])
            metrics.inc_error(indexer_name)
            outcome = f"error:upstream-code={upstream_error[0]}"
            raise NewznabError(*upstream_error)

        if response.status_code >= 400:
            outcome = f"error:status={response.status_code}"
            raise NewznabError(300 if response.status_code == 404 else 900)

        outcome = f"ok status={response.status_code} bytes={len(response.content)}"
        headers = {"Content-Disposition": f'attachment; filename="{_nzb_filename(token)}.nzb"'}
        return StreamingResponse(
            response.aiter_bytes(), media_type="application/x-nzb", headers=headers
        )
    finally:
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "getnzb end: function=getnzb indexer=%s outcome=%s elapsed_ms=%.1f",
                indexer_name,
                outcome,
                (time.monotonic() - started) * 1000,
            )


@router.get("/api")
async def newznab_api(request: Request) -> Response:
    """Newznab-compatible dispatcher for every supported ``t`` function."""
    query = request.query_params

    apikey = query.get("apikey")
    if not apikey:
        raise NewznabError(100, "Missing API key")
    if apikey not in request.app.state.hydra_api_keys:
        raise NewznabError(100, "Incorrect API key")
    # Remember the verified client identity for the per-client daily envelopes
    # charged by the search/getnzb handlers (only its hash is written to Redis).
    request.state.apikey = apikey

    function = query.get("t")
    if not function:
        raise NewznabError(200, "Missing parameter: t")
    if function not in _KNOWN_FUNCTIONS:
        raise NewznabError(202, f"No such function: {function}")

    o = query.get("o", "xml")

    if function == "caps":
        return _render(render_caps(_CAPS_SEARCH_TYPES, o), o)
    if function in _SEARCH_FUNCTIONS:
        return await _handle_search(request, function, o)
    if function == "details":
        return await _handle_details(request)
    return await _handle_getnzb(request)


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Dependency-free liveness probe."""
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> Response:
    """Readiness probe: ready only when Redis is reachable."""
    try:
        await request.app.state.redis.ping()
    except Exception as exc:
        # One concise line per probe cycle; full traceback only at DEBUG.
        logger.warning("readiness check failed: %s", exc)
        logger.debug("readiness check failed", exc_info=True)
        return JSONResponse(content={"status": "not ready"}, status_code=503)
    return JSONResponse(content={"status": "ready"})


@router.get("/metrics")
async def metrics_endpoint(request: Request) -> Response:
    """Expose Prometheus metrics (no authentication)."""
    registry = request.app.state.metrics.registry
    return Response(content=generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


def register_exception_handlers(app: FastAPI) -> None:
    """Install the Newznab error and catch-all exception handlers."""

    @app.exception_handler(NewznabError)
    async def _newznab_error_handler(_request: Request, exc: NewznabError) -> Response:
        return Response(
            content=render_error(exc.code, exc.description),
            media_type=XML_MEDIA_TYPE,
            status_code=200,
        )

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(request: Request, _exc: Exception) -> Response:
        # Newznab clients expect HTTP 200 even for server-side failures; the
        # original exception is logged, never leaked to the caller.
        logger.exception("unhandled error while serving %s", request.url.path)
        return Response(
            content=render_error(900, "Internal error"),
            media_type=XML_MEDIA_TYPE,
            status_code=200,
        )
