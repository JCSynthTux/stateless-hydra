"""Integration tests for the assembled FastAPI application.

The app is built from temporary YAML config with ``fakeredis`` as the Redis
backend; every upstream indexer call is intercepted by ``respx``. No live
services are required.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from datetime import UTC, datetime

import httpx
import pytest
import respx
from fakeredis import aioredis
from fastapi.testclient import TestClient
from lxml import etree

from stateless_hydra import tokens
from stateless_hydra.config import AppSettings, setup_logging
from stateless_hydra.exceptions import ConfigError
from stateless_hydra.main import create_app

API = "/api"
KEY = "test-key"
PEER_KEY = "peer-key"
GEEK = "https://nzbgeek.example.com/api"
SLUG = "https://slug.example.com/api"
DETAILSURL = "https://detailsurl.example.com/api"


def _slug_rss(base: str) -> str:
    """A variant of the sample feed with distinct titles/guids/descriptions."""
    return (
        base.replace("Sample One", "Slug One")
        .replace("Sample Two", "Slug Two")
        .replace("guid-one", "sguid-one")
        .replace("guid-two", "sguid-two")
        .replace("Mon, 02 Oct 2023 12:00:00 GMT", "Wed, 04 Oct 2023 12:00:00 GMT")
        .replace("Sun, 01 Oct 2023 12:00:00 GMT", "Sat, 30 Sep 2023 12:00:00 GMT")
    )


def _paged_rss(prefix: str, count: int, *, offset: int = 0, total: int | None = None) -> str:
    """A Newznab feed of ``count`` items ``prefix-<offset>``.. in a fixed order.

    ``total`` becomes the channel-level ``newznab:response total``; ``None``
    omits the element entirely (to exercise the fetched-item-count fallback).
    PubDates are identical so the caller's merge order survives the pubDate sort.
    """
    items = "".join(
        "<item>"
        f"<title>{prefix} {index}</title>"
        f'<guid isPermaLink="false">{prefix}-{index}</guid>'
        f"<link>https://example.invalid/{prefix}-{index}</link>"
        "<pubDate>Mon, 02 Oct 2023 12:00:00 GMT</pubDate>"
        "<category>5040</category>"
        "<size>1024</size>"
        "</item>"
        for index in range(offset, offset + count)
    )
    response = f'<newznab:response offset="{offset}" total="{total}"/>' if total is not None else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
        f"<channel><title>Paged</title>{response}{items}</channel></rss>"
    )


def _items(response_text: str) -> list:
    root = etree.fromstring(response_text.encode("utf-8"))
    return root.findall(".//item")


def _guids(response_text: str) -> list[str]:
    return [element.findtext("guid") for element in _items(response_text)]


def _enclosures(response_text: str) -> list:
    """The ``<enclosure>`` element of each item (``None`` when absent)."""
    return [item.find("enclosure") for item in _items(response_text)]


def _b64url_decode(value: str) -> bytes:
    """Decode a padding-stripped base64url token part."""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _aiostreams_surviving_items(response_text: str) -> list:
    """Port of AIOStreams' newznab item rules (scanner + ``getEnclosure``).

    AIOStreams' byte scanner drops an item with no title, and its newznab addon
    drops every item whose enclosure list has no entry whose ``type`` contains
    ``"nzb"`` (``if (!nzbUrl) continue;``). A feed can therefore carry a correct
    channel total while zero items survive -- the exact "totalResults N, no
    streams" signature. This mirrors both rules so a regression fails loudly.
    """
    surviving = []
    for item in _items(response_text):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        enclosure = item.find("enclosure")
        if enclosure is None:
            continue
        if "nzb" not in (enclosure.get("type") or "").lower():
            continue
        if not enclosure.get("url"):
            continue
        surviving.append(item)
    return surviving


def _response_total(response_text: str) -> str | None:
    root = etree.fromstring(response_text.encode("utf-8"))
    for element in root.iter():
        local = element.tag.rsplit("}", 1)[-1]
        if local == "response":
            return element.get("total")
    return None


def _guid_prefixes(response_text: str) -> list[str]:
    """The indexer name of each composed guid (the part before the token)."""
    return [guid.split(":", 1)[0] for guid in _guids(response_text)]


def _follow_enclosure(client, response_text: str, index: int = 0):
    """Fetch this proxy's own getnzb URL advertised on item ``index``."""
    url = httpx.URL(_enclosures(response_text)[index].get("url"))
    return client.get(url.path, params=dict(url.params))


def _esc(value: str) -> str:
    """Minimal XML text escaping for inline test feeds."""
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _single_item_rss(guid: str, link: str | None = None, *, permalink: bool = False) -> str:
    """A one-item Newznab feed with a controllable guid/link pair."""
    link = guid if link is None else link
    perma = "true" if permalink else "false"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
        "<channel><title>Sample</title>"
        '<newznab:response offset="0" total="1"/>'
        "<item>"
        "<title>Single Item</title>"
        f'<guid isPermaLink="{perma}">{_esc(guid)}</guid>'
        f"<link>{_esc(link)}</link>"
        "<pubDate>Mon, 02 Oct 2023 12:00:00 GMT</pubDate>"
        "<category>5040</category>"
        "<size>123456</size>"
        "</item></channel></rss>"
    )


# --- authentication and dispatch --------------------------------------------


def test_missing_api_key(client):
    response = client.get(API, params={"t": "search", "q": "ubuntu"})

    assert response.status_code == 200
    assert 'code="100"' in response.text


def test_incorrect_api_key(client):
    response = client.get(API, params={"t": "caps", "apikey": "nope"})

    assert response.status_code == 200
    assert 'code="100"' in response.text


def test_missing_t_yields_200(client):
    response = client.get(API, params={"apikey": KEY})

    assert response.status_code == 200
    assert 'code="200"' in response.text


def test_unknown_t_yields_202(client):
    response = client.get(API, params={"t": "wat", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="202"' in response.text


def test_caps_xml(client):
    response = client.get(API, params={"t": "caps", "apikey": KEY})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert "<caps>" in response.text
    assert "<searching>" in response.text
    assert "tv-search" in response.text


def test_caps_xml_advertises_tv_and_movie_id_params(client):
    response = client.get(API, params={"t": "caps", "apikey": KEY})

    assert response.status_code == 200
    root = etree.fromstring(response.content)
    searching = root.find("searching")
    assert searching is not None
    tv = searching.find("tv-search")
    assert tv is not None
    assert tv.get("supportedParams") == "q,tvdbid,imdbid,season,ep"
    movie = searching.find("movie-search")
    assert movie is not None
    assert movie.get("supportedParams") == "q,imdbid,tmdbid"


def test_caps_json(client):
    response = client.get(API, params={"t": "caps", "apikey": KEY, "o": "json"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    data = response.json()
    assert "searching" in data["caps"]
    assert "search" in data["caps"]["searching"]


# --- search aggregation ------------------------------------------------------


@respx.mock
def test_search_aggregates_both_indexers_and_sorts_by_pubdate(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert response.status_code == 200
    assert len(_items(response.text)) == 4
    assert _response_total(response.text) == "4"
    # Newest first: slug (04 Oct), geek (02 Oct), geek (01 Oct), slug (30 Sep).
    assert _guid_prefixes(response.text) == ["slug", "nzbgeek", "nzbgeek", "slug"]


@respx.mock
def test_search_skips_disabled_indexer(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))
    ghost = respx.get("https://ghost.example.com/api").mock(
        return_value=httpx.Response(200, text=sample_rss)
    )

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert len(_items(response.text)) == 4
    assert ghost.call_count == 0


@respx.mock
def test_search_limit_slices_items_but_keeps_total(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "limit": "1"})

    assert len(_items(response.text)) == 1
    assert _response_total(response.text) == "4"


@respx.mock
def test_search_items_carry_nzb_enclosure_pointing_at_our_getnzb(client, sample_rss):
    # AIOStreams' newznab integration reads the NZB URL from <enclosure> and
    # silently drops every item without an ``application/x-nzb`` one. The URL
    # must be our own getnzb endpoint (composed guid) so downloads stay routed
    # through the limit tracker instead of leaking an upstream indexer key.
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    enclosures = _enclosures(response.text)
    assert all(enclosure is not None for enclosure in enclosures)
    assert all(enclosure.get("type") == "application/x-nzb" for enclosure in enclosures)
    # The enclosure URL targets our own /api and carries the composed guid,
    # url-encoded, plus the caller's key.
    first = enclosures[0]
    params = dict(httpx.URL(first.get("url")).params)
    assert first.get("url").startswith(f"http://testserver{API}?")
    assert params["t"] == "get"
    assert params["id"].startswith("slug:")
    assert params["apikey"] == KEY
    assert first.get("length") == "123456"
    # The client-facing URL must not leak the upstream URL or its query tokens.
    assert "https://" not in params["id"]
    assert "r=" not in params["id"]
    assert "i=" not in params["id"]


@respx.mock
def test_download_links_use_configured_public_base_url(settings, fake_redis, sample_rss):
    # A configured public base must win over the client-supplied Host header,
    # which an attacker (or a caching intermediary) can choose freely.
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))
    configured = settings.model_copy(update={"public_base_url": "https://hydra.example.com"})
    public_app = create_app(configured, redis_client=fake_redis)

    with TestClient(public_app) as public_client:
        response = public_client.get(
            API,
            params={"t": "search", "q": "ubuntu", "apikey": KEY},
            headers={"Host": "attacker.example"},
        )

    assert response.status_code == 200
    items = _items(response.text)
    assert items
    assert "attacker.example" not in response.text
    for item, enclosure in zip(items, _enclosures(response.text), strict=True):
        assert enclosure is not None
        assert enclosure.get("url").startswith("https://hydra.example.com/api?")
        assert item.findtext("link").startswith("https://hydra.example.com/api?")
        params = dict(httpx.URL(enclosure.get("url")).params)
        assert params["t"] == "get"
        assert params["apikey"] == KEY


@respx.mock
def test_download_links_with_path_bearing_public_base_have_no_double_slash(
    settings, fake_redis, sample_rss
):
    # A path-bearing base (e.g. behind an ingress sub-path) is legal and must be
    # used as-is: base + request path, never with an accidental double slash.
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))
    configured = settings.model_copy(update={"public_base_url": "https://hydra.example.com/api"})
    public_app = create_app(configured, redis_client=fake_redis)

    with TestClient(public_app) as public_client:
        response = public_client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert response.status_code == 200
    items = _items(response.text)
    assert items
    expected_prefix = "https://hydra.example.com/api/api?"
    for item, enclosure in zip(items, _enclosures(response.text), strict=True):
        assert enclosure is not None
        url = enclosure.get("url")
        assert url.startswith(expected_prefix)
        assert "//" not in url.split("://", 1)[1]
        assert item.findtext("link").startswith(expected_prefix)
        params = dict(httpx.URL(url).params)
        assert params["t"] == "get"
        assert params["apikey"] == KEY


@respx.mock
def test_search_items_survive_aiostreams_newznab_rules_and_enclosure_grabs(client, sample_rss):
    # Regression guard for the AIOStreams 0-stream signature: a correct
    # envelope total with zero surviving items. Every rendered item must carry
    # a title and an ``application/x-nzb`` enclosure, the enclosure URL must
    # point at our own getnzb endpoint carrying the composed token guid, and
    # following that enclosure must return the NZB through the Redis token
    # store (never the upstream URL).
    def _geek(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("t") == "getnzb":
            return httpx.Response(200, content=b"real-nzb")
        return httpx.Response(200, text=sample_rss)

    respx.get(GEEK).mock(side_effect=_geek)

    search = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )

    items = _items(search.text)
    assert len(items) == 2
    assert len(_aiostreams_surviving_items(search.text)) == len(items)

    for item in items:
        enclosure = item.find("enclosure")
        assert enclosure is not None
        assert enclosure.get("type") == "application/x-nzb"
        url = httpx.URL(enclosure.get("url"))
        params = dict(url.params)
        assert url.path == API
        assert params["t"] == "get"
        # The enclosure advertises the composed guid (indexer:token), which is
        # also the item's guid and never the upstream guid.
        assert params["id"] == item.findtext("guid")
        assert params["id"].startswith("nzbgeek:")
        assert params["apikey"] == KEY
        assert "https://" not in params["id"]

    download = _follow_enclosure(client, search.text)
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/x-nzb"
    assert download.content == b"real-nzb"


@respx.mock
def test_enclosure_url_round_trips_through_getnzb(client, sample_rss):
    def _geek(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("t") == "getnzb":
            return httpx.Response(200, content=b"real-nzb")
        return httpx.Response(200, text=sample_rss)

    respx.get(GEEK).mock(side_effect=_geek)
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    search = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )
    enclosure = _enclosures(search.text)[0]
    # Follow the advertised download URL. With respx installed, TestClient must
    # be given a relative path so the request reaches the ASGI app; the parsed
    # path+query is behaviourally identical to what a real client fetches.
    url = httpx.URL(enclosure.get("url"))
    download = client.get(url.path, params=dict(url.params))

    assert download.status_code == 200
    assert download.content == b"real-nzb"
    assert download.headers["content-type"] == "application/x-nzb"


@respx.mock
def test_enclosure_url_has_aiostreams_hashable_shape(client, sample_rss):
    # AIOStreams identifies an NZB by hashing its URL. Its ``hashNzbUrl``
    # recognises ``/api?t=get&id=...`` and keeps ``t``+``id``; with the old
    # ``t=getnzb`` it did not match and fell back to stripping the whole query,
    # so every item hashed to the same ``/api`` value, collapsing all results
    # into one release (wrong file selection and deduplication). Guard the
    # shape and per-item identity.
    def _geek(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("t") == "getnzb":
            return httpx.Response(200, content=b"real-nzb")
        return httpx.Response(200, text=sample_rss)

    respx.get(GEEK).mock(side_effect=_geek)

    search = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )

    ids = []
    for enclosure in _enclosures(search.text):
        assert enclosure is not None
        url = httpx.URL(enclosure.get("url"))
        params = dict(url.params)
        assert url.path == API
        assert params["t"] == "get"
        ids.append(params["id"])
    assert len(ids) >= 2
    # Distinct ids keep distinct canonical hashes; a shared one would collide.
    assert len(set(ids)) == len(ids)

    # The advertised ``t=get`` download function is served, not just advertised.
    download = _follow_enclosure(client, search.text)
    assert download.status_code == 200
    assert download.content == b"real-nzb"


@respx.mock
def test_search_json_shape(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "o": "json"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    data = response.json()
    assert data["results"]["channel"]["total"] == 4
    items = data["results"]["channel"]["items"]
    assert len(items) == 4
    assert items[0]["guid"].startswith("slug:")


@respx.mock
def test_missing_search_parameter_yields_200(client):
    response = client.get(API, params={"t": "search", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="200"' in response.text


def test_bad_offset_yields_201(client):
    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "offset": "-1"})

    assert response.status_code == 200
    assert 'code="201"' in response.text


@respx.mock
def test_limit_zero_returns_empty_result_without_upstream(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    slug = respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "limit": "0"})

    assert response.status_code == 200
    assert _items(response.text) == []
    assert _response_total(response.text) == "0"
    assert geek.call_count == 0
    assert slug.call_count == 0


@respx.mock
def test_music_track_is_a_valid_search_param_and_is_forwarded(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "music", "track": "mysong", "apikey": KEY})

    assert response.status_code == 200
    assert "Missing query parameter" not in response.text
    assert _items(response.text)
    assert geek.calls[0].request.url.params.get("track") == "mysong"


@respx.mock
def test_search_strips_tt_prefix_from_imdbid(client, sample_rss):
    """nZEDb-style indexers (miatrix) match IMDb ids numerically.

    Radarr/AIOStreams send the canonical ``tt``-prefixed form; forwarding it
    verbatim made miatrix answer with an empty feed. nzbhydra2 strips the
    prefix, so the id must reach the indexer as ``0903747``.
    """
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "tvsearch", "imdbid": "tt0903747", "apikey": KEY})

    assert response.status_code == 200
    assert _items(response.text)
    assert geek.calls[0].request.url.params.get("imdbid") == "0903747"


@respx.mock
def test_tvsearch_with_only_tvdbid_is_accepted_and_forwarded(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    slug = respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "tvsearch", "tvdbid": "123456", "apikey": KEY})

    assert response.status_code == 200
    assert "Missing query parameter" not in response.text
    assert _items(response.text)
    geek_params = dict(geek.calls[0].request.url.params)
    assert geek_params.get("tvdbid") == "123456"
    assert geek_params.get("t") == "tvsearch"
    assert "imdbid" not in geek_params
    # An indexer that only advertises plain search still receives the id, with
    # the function downgraded to ``search``.
    slug_params = dict(slug.calls[0].request.url.params)
    assert slug_params.get("tvdbid") == "123456"
    assert slug_params.get("t") == "search"


@pytest.mark.parametrize(
    ("params", "expected_t", "expected_params"),
    [
        (
            {"t": "tvsearch", "tvdbid": "75299", "season": "2", "ep": "10", "apikey": KEY},
            "tvsearch",
            {"tvdbid": "75299", "season": "2", "ep": "10"},
        ),
        (
            {"t": "movie", "imdbid": "0111161", "apikey": KEY},
            "movie",
            {"imdbid": "0111161"},
        ),
    ],
)
@respx.mock
def test_indexer_without_search_types_receives_native_function(
    tmp_path, fake_redis, sample_rss, params, expected_t, expected_params
):
    """An indexer without an explicit searchTypes list supports every function."""
    (tmp_path / "indexers.yaml").write_text(
        "indexers:\n"
        "  - name: defaultsearch\n"
        "    host: https://defaultsearch.example.com\n"
        "    apiPath: /api\n"
        "    apiKeyRef: ds_key\n",
        encoding="utf-8",
    )
    (tmp_path / "api-keys.yaml").write_text(
        "apiKeys:\n  ds_key: ds-secret\nhydraApiKeys:\n  - test-key\n",
        encoding="utf-8",
    )
    settings = AppSettings(
        indexers_file=str(tmp_path / "indexers.yaml"),
        api_keys_file=str(tmp_path / "api-keys.yaml"),
        log_level="CRITICAL",
        nzb_token_signing_key="test-signing-key-0123456789abcdef",
    )
    search_app = create_app(settings, redis_client=fake_redis)
    route = respx.get("https://defaultsearch.example.com/api").mock(
        return_value=httpx.Response(200, text=sample_rss)
    )

    with TestClient(search_app) as search_client:
        response = search_client.get(API, params=params)

    assert response.status_code == 200
    assert route.call_count == 1
    upstream_params = route.calls[0].request.url.params
    assert upstream_params.get("t") == expected_t
    for name, value in expected_params.items():
        assert upstream_params.get(name) == value


@respx.mock
def test_restricted_search_types_still_downgrades_tvsearch(tmp_path, fake_redis, sample_rss):
    """An explicit searchTypes: [search] still forces t=search for tvsearch."""
    (tmp_path / "indexers.yaml").write_text(
        "indexers:\n"
        "  - name: restricted\n"
        "    host: https://restricted.example.com\n"
        "    apiPath: /api\n"
        "    apiKeyRef: restricted_key\n"
        "    searchTypes: [search]\n",
        encoding="utf-8",
    )
    (tmp_path / "api-keys.yaml").write_text(
        "apiKeys:\n  restricted_key: restricted-secret\nhydraApiKeys:\n  - test-key\n",
        encoding="utf-8",
    )
    settings = AppSettings(
        indexers_file=str(tmp_path / "indexers.yaml"),
        api_keys_file=str(tmp_path / "api-keys.yaml"),
        log_level="CRITICAL",
        nzb_token_signing_key="test-signing-key-0123456789abcdef",
    )
    restricted_app = create_app(settings, redis_client=fake_redis)
    route = respx.get("https://restricted.example.com/api").mock(
        return_value=httpx.Response(200, text=sample_rss)
    )

    with TestClient(restricted_app) as restricted_client:
        response = restricted_client.get(
            API,
            params={"t": "tvsearch", "tvdbid": "75299", "season": "2", "ep": "10", "apikey": KEY},
        )

    assert response.status_code == 200
    upstream_params = route.calls[0].request.url.params
    assert upstream_params.get("t") == "search"
    assert upstream_params.get("tvdbid") == "75299"
    assert upstream_params.get("season") == "2"
    assert upstream_params.get("ep") == "10"


def test_tvsearch_without_query_or_id_yields_200(client):
    response = client.get(API, params={"t": "tvsearch", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="200"' in response.text


@pytest.mark.parametrize(
    ("param", "value"),
    [("rid", "12345"), ("tmdbid", "67890")],
)
@respx.mock
def test_tvsearch_with_only_non_imdb_id_is_accepted_and_forwarded(client, sample_rss, param, value):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "tvsearch", param: value, "apikey": KEY})

    assert response.status_code == 200
    assert "Missing query parameter" not in response.text
    assert _items(response.text)
    geek_params = dict(geek.calls[0].request.url.params)
    assert geek_params.get(param) == value
    assert geek_params.get("t") == "tvsearch"


@pytest.mark.parametrize(
    "params",
    [
        {"t": "tvsearch", "imdbid": "0903747", "apikey": KEY},
        {"t": "tvsearch", "q": "breaking bad", "apikey": KEY},
        {"t": "search", "imdbid": "0903747", "apikey": KEY},
    ],
)
@respx.mock
def test_search_accepts_id_param_without_q(client, sample_rss, params):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params=params)

    assert response.status_code == 200
    assert "Missing query parameter" not in response.text
    assert _items(response.text)
    geek_params = dict(geek.calls[0].request.url.params)
    if "imdbid" in params:
        assert geek_params.get("imdbid") == "0903747"
    if "q" not in params:
        # An omitted ``q`` must not be forwarded as an empty query term.
        assert "q" not in geek_params


@pytest.mark.parametrize(
    "params",
    [
        {"t": "search", "season": "1", "apikey": KEY},
        {"t": "search", "ep": "2", "apikey": KEY},
        {"t": "tvsearch", "season": "1", "ep": "2", "apikey": KEY},
    ],
)
@respx.mock
def test_search_with_only_season_or_ep_remains_accepted(client, sample_rss, params):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params=params)

    assert response.status_code == 200
    assert "Missing query parameter" not in response.text
    assert _items(response.text)


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"t": "book", "year": "2020", "apikey": KEY}, ("year", "2020")),
        ({"t": "music", "title": "x", "apikey": KEY}, ("title", "x")),
    ],
)
@respx.mock
def test_cross_category_search_params_are_accepted_and_forwarded(
    client, sample_rss, params, expected
):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params=params)

    assert response.status_code == 200
    assert "Missing query parameter" not in response.text
    assert _items(response.text)
    name, value = expected
    assert dict(geek.calls[0].request.url.params).get(name) == value


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ("tt0903747", "0903747"),
        ("TT0903747", "0903747"),
        ("0903747", "0903747"),
        ("  tt0903747  ", "0903747"),
    ],
)
@respx.mock
def test_search_normalizes_imdbid_forms(client, sample_rss, sent, expected):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    client.get(API, params={"t": "tvsearch", "imdbid": sent, "apikey": KEY})

    assert geek.calls[0].request.url.params.get("imdbid") == expected


@respx.mock
def test_upstream_limit_is_capped_by_max_results_per_indexer(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert geek.calls[0].request.url.params.get("limit") == "10"


@respx.mock
def test_indexer_categories_are_forwarded_upstream(tmp_path, fake_redis, sample_rss):
    """A configured indexer ``categories`` list becomes an upstream ``cat`` param.

    The setting is documented as "None -> all"; a client that sends no ``cat``
    must have the indexer's configured categories applied. An explicit client
    ``cat`` wins over the configured default.
    """
    (tmp_path / "indexers.yaml").write_text(
        "indexers:\n"
        "  - name: catindexer\n"
        "    host: https://cat.example.com\n"
        "    apiPath: /api\n"
        "    apiKeyRef: cat_key\n"
        "    categories: [2000, 5000]\n",
        encoding="utf-8",
    )
    (tmp_path / "api-keys.yaml").write_text(
        "apiKeys:\n  cat_key: cat-secret\nhydraApiKeys:\n  - test-key\n",
        encoding="utf-8",
    )
    settings = AppSettings(
        indexers_file=str(tmp_path / "indexers.yaml"),
        api_keys_file=str(tmp_path / "api-keys.yaml"),
        log_level="CRITICAL",
        nzb_token_signing_key="test-signing-key-0123456789abcdef",
    )
    cat_app = create_app(settings, redis_client=fake_redis)
    route = respx.get("https://cat.example.com/api").mock(
        return_value=httpx.Response(200, text=sample_rss)
    )

    with TestClient(cat_app) as cat_client:
        cat_client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})
        cat_client.get(API, params={"t": "search", "q": "ubuntu", "cat": "2040", "apikey": KEY})

    assert route.calls[0].request.url.params.get("cat") == "2000,5000"
    assert route.calls[1].request.url.params.get("cat") == "2040"


@respx.mock
def test_offset_slices_items_but_keeps_total(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(
        API,
        params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek", "offset": "1"},
    )

    assert len(_items(response.text)) == 1
    assert _response_total(response.text) == "2"
    assert _guid_prefixes(response.text) == ["nzbgeek"]


@respx.mock
def test_search_total_sums_upstream_totals_not_fetched_items(client, sample_rss):
    # An indexer may report a channel total larger than the items on this page
    # (its result set is wider than the slice it returned). The response total
    # must be the sum of upstream totals (10 + 2), never the number of items
    # fetched (4).
    truncated_feed = sample_rss.replace('total="2"', 'total="10"')
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=truncated_feed))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert len(_items(response.text)) == 4
    assert _response_total(response.text) == "12"


@respx.mock
def test_deep_page_fetches_second_upstream_request_with_offset(client):
    """A client page past the first window must fetch a second upstream page.

    The issue's exact repro: the indexer cap is 10, the client asks for 5 items
    at ``offset=10`` (``indexer_limit = min(5, 10) = 5``). The first request
    fetches its window (5 items), the second starts exactly where the first
    window ends (``offset=5``) and fetches ``min(10 + 5 - 5, 10) = 10`` items.
    The two windows are contiguous (upstream ranks 0-14), so the client's
    ``ordered[10:15]`` slice resolves to the second page's content instead of
    the empty page the bug produced.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("offset") == "5":
            return httpx.Response(200, text=_paged_rss("page", 10, offset=5, total=100))
        return httpx.Response(200, text=_paged_rss("win", 5, total=100))

    geek = respx.get(GEEK).mock(side_effect=handler)

    response = client.get(
        API,
        params={
            "t": "search",
            "q": "ubuntu",
            "apikey": KEY,
            "indexer": "nzbgeek",
            "offset": "10",
            "limit": "5",
        },
    )

    titles = [item.findtext("title") for item in _items(response.text)]
    assert titles == [f"page {index}" for index in range(10, 15)]
    assert len(titles) == 5
    # The reported total is the upstream channel total, not the fetched count.
    assert _response_total(response.text) == "100"
    second = [call.request for call in geek.calls if call.request.url.params.get("offset") == "5"]
    assert len(second) == 1
    assert second[0].url.params.get("offset") == "5"
    assert second[0].url.params.get("limit") == "10"


@respx.mock
def test_deep_page_when_offset_is_below_the_window_is_contiguous(client):
    """When offset < indexer_limit the two windows must stay contiguous.

    Client ``offset=3&limit=5`` with a 10-item cap: the first request fetches
    offsets 0-4 (``indexer_limit = 5``) and the second starts exactly at 5,
    fetching ``min(3 + 5 - 5, 10) = 3`` items (offsets 5-7). The requested page
    then resolves to upstream offsets 3-7 with no overlap or duplicate.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        start = int(params.get("offset") or 0)
        count = int(params.get("limit") or 0)
        return httpx.Response(200, text=_paged_rss("geek", count, offset=start, total=100))

    geek = respx.get(GEEK).mock(side_effect=handler)

    response = client.get(
        API,
        params={
            "t": "search",
            "q": "ubuntu",
            "apikey": KEY,
            "indexer": "nzbgeek",
            "offset": "3",
            "limit": "5",
        },
    )

    titles = [item.findtext("title") for item in _items(response.text)]
    assert geek.call_count == 2
    assert titles == [f"geek {index}" for index in range(3, 8)]
    assert len(titles) == len(set(titles))
    second = [call.request for call in geek.calls if call.request.url.params.get("offset") == "5"]
    assert len(second) == 1
    assert second[0].url.params.get("limit") == "3"


@respx.mock
def test_deep_page_second_requests_are_cached_separately(client):
    """Each distinct second-page request is its own cache entry.

    After a search at ``offset=5`` (second request: upstream ``offset=10`` with
    ``limit=5``), a later search at ``offset=10`` -- whose window request is a
    cache hit -- must still issue a fresh upstream request for
    ``offset=10&limit=10``, proving the cache key distinguishes the two
    second-page requests. ``slug`` is used because it has no daily API-hit cap.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raw = request.url.params.get("offset")
        start = int(raw) if raw is not None else 0
        return httpx.Response(200, text=_paged_rss("geek", 10, offset=start, total=100))

    slug = respx.get(SLUG).mock(side_effect=handler)

    base = {"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "slug", "limit": "10"}
    client.get(API, params={**base, "offset": "5"})
    assert slug.call_count == 2  # window + offset=10&limit=5

    client.get(API, params={**base, "offset": "10"})
    # Window request was a cache hit; the offset=10&limit=10 request is new.
    assert slug.call_count == 3
    requested = {
        (call.request.url.params.get("offset"), call.request.url.params.get("limit"))
        for call in slug.calls
    }
    assert requested == {(None, "10"), ("10", "5"), ("10", "10")}


@respx.mock
def test_no_deep_page_fetch_when_offset_is_zero(client):
    """offset=0 never pays for a second request even when limit exceeds the cap.

    With the default ``limit=100`` capped to 10, an unguarded
    ``offset + limit > indexer_limit`` would fire a duplicate offset=0 request.
    """

    geek = respx.get(GEEK).mock(
        return_value=httpx.Response(200, text=_paged_rss("geek", 10, total=100))
    )

    response = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )

    assert len(_items(response.text)) == 10
    assert geek.call_count == 1
    assert geek.calls[0].request.url.params.get("offset") is None


@respx.mock
def test_no_deep_page_fetch_when_first_window_is_exhausted(client, sample_rss):
    """A first response shorter than the window means no second request.

    nzbgeek returns only 2 items (< the 10-item window), so even a nonzero
    offset cannot find anything beyond the fetched window.
    """

    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))

    response = client.get(
        API,
        params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek", "offset": "1"},
    )

    assert len(_items(response.text)) == 1
    assert _response_total(response.text) == "2"
    assert geek.call_count == 1


@respx.mock
def test_deep_page_request_failure_keeps_first_page_items(client):
    """A failed offset request must not fail the search; the window survives.

    The limit tracker and error handling treat the second request like any
    other, but a failure on it is swallowed so the first request's items are
    still returned (never a 900-style error).
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("offset") == "10":
            raise httpx.ConnectError("offset request boom")
        return httpx.Response(200, text=_paged_rss("win", 10, total=100))

    geek = respx.get(GEEK).mock(side_effect=handler)

    response = client.get(
        API,
        params={
            "t": "search",
            "q": "ubuntu",
            "apikey": KEY,
            "indexer": "nzbgeek",
            "offset": "5",
            "limit": "10",
        },
    )

    assert response.status_code == 200
    assert 'code="900"' not in response.text
    titles = [item.findtext("title") for item in _items(response.text)]
    assert titles == [f"win {index}" for index in range(5, 10)]
    assert geek.call_count == 2


@respx.mock
def test_response_total_falls_back_to_item_count_without_channel_response(client):
    """A feed lacking ``newznab:response`` reports the fetched item count."""
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=_paged_rss("geek", 3)))

    response = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )

    assert len(_items(response.text)) == 3
    assert _response_total(response.text) == "3"


@respx.mock
def test_no_eligible_indexer_yields_203(client, sample_rss):
    # Filtering to the disabled "ghost" indexer leaves no eligible indexer.
    ghost = respx.get("https://ghost.example.com/api").mock(
        return_value=httpx.Response(200, text=sample_rss)
    )

    response = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "ghost"}
    )

    assert response.status_code == 200
    assert 'code="203"' in response.text
    assert ghost.call_count == 0


# --- caching -----------------------------------------------------------------


@respx.mock
def test_second_identical_search_is_served_from_cache(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    slug = respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    params = {"t": "search", "q": "ubuntu", "apikey": KEY}
    client.get(API, params=params)
    client.get(API, params=params)

    assert geek.call_count == 1
    assert slug.call_count == 1
    metrics = client.get("/metrics").text
    assert 'stateless_hydra_cache_hits_total{indexer="nzbgeek"} 1.0' in metrics


@respx.mock
def test_different_query_is_a_cache_miss(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})
    client.get(API, params={"t": "search", "q": "debian", "apikey": KEY})

    assert geek.call_count == 2


@respx.mock
def test_malformed_upstream_response_is_not_cached(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text="<rss><channel>"))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    params = {"t": "search", "q": "ubuntu", "apikey": KEY}
    first = client.get(API, params=params)
    second = client.get(API, params=params)

    assert first.status_code == 200
    assert second.status_code == 200
    # The malformed payload must not be cached: the second search re-queries it.
    assert geek.call_count == 2


@respx.mock
async def test_separator_in_value_does_not_collide_with_two_params(
    settings, fake_redis, sample_rss
):
    """A U+001F inside a value must not alias a two-parameter query.

    Under the old separator-join preimage these two distinct queries hashed to
    the same cache key, so the second was served the first's results.
    """
    app = create_app(settings, redis_client=fake_redis)
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        first = await ac.get(f"{API}?t=search&q=ubuntu&zzz=x%1Fzzzz=y&apikey={KEY}&indexer=nzbgeek")
        second = await ac.get(
            API,
            params={
                "t": "search",
                "q": "ubuntu",
                "zzz": "x",
                "zzzz": "y",
                "apikey": KEY,
                "indexer": "nzbgeek",
            },
        )

    assert first.status_code == 200
    assert second.status_code == 200
    # Distinct queries: the second made its own upstream call instead of being
    # answered from the first's cache entry.
    assert geek.call_count == 2
    keys = await fake_redis.keys("stateless_hydra:cache:nzbgeek:*")
    assert len(keys) == 2


@respx.mock
async def test_cache_write_failure_does_not_fail_search(
    monkeypatch, settings, fake_redis, sample_rss
):
    """A Redis write error must not turn a successful upstream fetch into 900."""
    app = create_app(settings, redis_client=fake_redis)
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))

    async def _fail(*args, **kwargs):
        raise ConnectionError("redis write failed")

    monkeypatch.setattr(fake_redis, "set", _fail)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            API,
            params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"},
        )

    assert response.status_code == 200
    assert 'code="900"' not in response.text
    assert _guid_prefixes(response.text) == ["nzbgeek", "nzbgeek"]


@respx.mock
async def test_corrupt_cached_body_is_deleted_and_refetched(settings, fake_redis, sample_rss):
    """A cached body that no longer parses is dropped instead of re-served."""
    app = create_app(settings, redis_client=fake_redis)
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    params = {"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        first = await ac.get(API, params=params)
        keys = await fake_redis.keys("stateless_hydra:cache:nzbgeek:*")
        assert len(keys) == 1
        await fake_redis.set(keys[0], "<rss><channel>")
        # The refetch also returns an unparseable body, so nothing is re-cached
        # and the poisoned key stays deleted.
        geek.mock(return_value=httpx.Response(200, text="<rss><channel>"))
        second = await ac.get(API, params=params)

    assert first.status_code == 200
    assert second.status_code == 200
    # The corrupt entry was not re-served: the request went upstream again.
    assert geek.call_count == 2
    assert await fake_redis.keys("stateless_hydra:cache:nzbgeek:*") == []


@respx.mock
async def test_non_utf8_cached_body_is_dropped_and_refetched(settings, fake_redis, sample_rss):
    """A non-UTF-8 cache entry is a poisoned entry, not a fatal decode error.

    Decoding used to raise ``UnicodeDecodeError`` outside the corrupt-cache
    path, so one bad entry answered 900 for every matching search until its TTL
    expired. It now decodes with replacement characters, fails the parse, and
    flows into the delete-and-refetch branch like any other corrupt body.
    """
    app = create_app(settings, redis_client=fake_redis)
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    params = {"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    poisoned = b"\xff\xfe\x00<rss><channel>"  # invalid UTF-8 and unparseable

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        first = await ac.get(API, params=params)
        assert first.status_code == 200
        keys = await fake_redis.keys("stateless_hydra:cache:nzbgeek:*")
        assert len(keys) == 1
        await fake_redis.set(keys[0], poisoned)
        second = await ac.get(API, params=params)
        stored = await fake_redis.get(keys[0])

    assert second.status_code == 200
    assert 'code="900"' not in second.text
    # The poisoned entry was dropped and the request went upstream again,
    # serving a normal result set rather than an error.
    assert geek.call_count == 2
    assert _guid_prefixes(second.text) == ["nzbgeek", "nzbgeek"]
    # The invalid bytes are gone: the fresh body replaced the poisoned value.
    assert stored is not None
    assert poisoned not in stored


_UPSTREAM_ERROR_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<error code="203" description="Function not available"/>'
)

_EMPTY_RSS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
    '<channel><title>Empty</title><newznab:response offset="0" total="0"/></channel></rss>'
)


@respx.mock
def test_search_upstream_error_xml_is_not_a_silent_empty_result(client, sample_rss):
    """HTTP 200 + ``<error/>`` must be an indexer error, not a valid empty feed.

    nZEDb answers every failure with HTTP 200, so an error body has no channel
    and used to parse as an empty (but successful) feed -- a silent zero result.
    It must be skipped, logged/counted, and left uncached.
    """
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=_UPSTREAM_ERROR_XML))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    params = {"t": "search", "q": "ubuntu", "apikey": KEY}
    first = client.get(API, params=params)
    second = client.get(API, params=params)

    assert first.status_code == 200
    assert second.status_code == 200
    # The healthy indexer's results still flow; the error is not a valid feed.
    assert _guid_prefixes(first.text) == ["slug", "slug"]
    # The error body must not be cached, so the second search re-queries it.
    assert geek.call_count == 2
    metrics = client.get("/metrics").text
    assert 'stateless_hydra_indexer_errors_total{indexer="nzbgeek"} 2.0' in metrics


@respx.mock
def test_all_indexers_upstream_error_xml_yields_900(client):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=_UPSTREAM_ERROR_XML))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_UPSTREAM_ERROR_XML))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="900"' in response.text
    metrics = client.get("/metrics").text
    assert 'stateless_hydra_indexer_errors_total{indexer="nzbgeek"} 1.0' in metrics
    assert 'stateless_hydra_indexer_errors_total{indexer="slug"} 1.0' in metrics


@respx.mock
def test_oversized_upstream_search_body_is_skipped_not_500(settings, fake_redis):
    """A body over the cap degrades to the normal indexer-failure mapping."""
    capped_settings = settings.model_copy(update={"max_upstream_body_mib": 1})
    capped_app = create_app(capped_settings, redis_client=fake_redis)
    respx.get(GEEK).mock(return_value=httpx.Response(200, text="<rss>" + "x" * (1024 * 1024)))

    with TestClient(capped_app) as capped_client:
        response = capped_client.get(
            API,
            params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"},
        )

    assert response.status_code == 200
    # The indexer is skipped and the all-failed mapping (900) is returned; the
    # oversized body never becomes a 500 or a partial feed.
    assert 'code="900"' in response.text


@respx.mock
def test_over_item_limit_feed_is_skipped_not_500(client):
    """`parse_indexer_rss` ValueError degrades to the indexer-error mapping."""
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=_paged_rss("geek", 1001)))

    response = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )

    assert response.status_code == 200
    assert 'code="900"' in response.text


@respx.mock
def test_legit_empty_feed_is_not_an_indexer_error(client, sample_rss):
    """A real ``total="0"`` feed means "no matches", not an upstream failure."""
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=_EMPTY_RSS))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert response.status_code == 200
    assert _guid_prefixes(response.text) == ["slug", "slug"]
    metrics = client.get("/metrics").text
    assert 'stateless_hydra_indexer_errors_total{indexer="nzbgeek"} 1.0' not in metrics


# --- API hit limits ----------------------------------------------------------


@respx.mock
def test_exhausted_indexer_is_skipped_but_other_answers(client, sample_rss):
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    slug = respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    for query in ("one", "two", "three"):
        response = client.get(API, params={"t": "search", "q": query, "apikey": KEY})
        assert response.status_code == 200

    assert geek.call_count == 2
    assert slug.call_count == 3


@respx.mock
def test_exhausted_indexer_filtered_alone_yields_910(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    for query in ("one", "two"):
        client.get(API, params={"t": "search", "q": query, "apikey": KEY})

    response = client.get(
        API, params={"t": "search", "q": "three", "apikey": KEY, "indexer": "nzbgeek"}
    )

    assert response.status_code == 200
    assert 'code="910"' in response.text


# --- NZB download limits -----------------------------------------------------


@respx.mock
@respx.mock
def test_getnzb_succeeds_then_hits_930(client, sample_rss):
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(GEEK, params={"t": "getnzb", "id": "guid-one"}).mock(
        return_value=httpx.Response(200, content=b"fake-nzb")
    )

    search = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )
    enclosure = _enclosures(search.text)[0]
    url = httpx.URL(enclosure.get("url"))
    request_params = dict(url.params)

    first = client.get(url.path, params=request_params)

    assert first.status_code == 200
    assert first.content == b"fake-nzb"
    assert first.headers["content-type"] == "application/x-nzb"
    assert first.headers["content-disposition"].endswith('.nzb"')

    second = client.get(url.path, params=request_params)

    assert second.status_code == 200
    assert 'code="930"' in second.text


def test_getnzb_bad_guid_yields_300(client):
    response = client.get(API, params={"t": "getnzb", "id": "nocolon", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text


@respx.mock
def test_getnzb_disabled_indexer_yields_300_without_upstream(client):
    ghost = respx.get("https://ghost.example.com/api").mock(
        return_value=httpx.Response(200, content=b"should-not-be-served")
    )

    response = client.get(API, params={"t": "getnzb", "id": "ghost:xyz", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text
    assert ghost.call_count == 0


# --- per-client daily envelopes ----------------------------------------------


@respx.mock
def test_per_client_api_hit_limit_skips_attacker_but_not_peer(settings, fake_redis, sample_rss):
    """One client exhausting its daily envelope must not starve another.

    ``per_client_api_hit_limit=2`` is exactly enough for both indexers on one
    search, so the attacker's first search is served and its second is skipped
    everywhere (910) without spending any indexer budget -- after which a peer's
    identical search still reaches both indexers.
    """
    capped = settings.model_copy(update={"per_client_api_hit_limit": 2})
    capped_app = create_app(capped, redis_client=fake_redis)
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    slug = respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    with TestClient(capped_app) as capped_client:
        first = capped_client.get(API, params={"t": "search", "q": "attacker-one", "apikey": KEY})
        assert 'code="910"' not in first.text
        assert (geek.call_count, slug.call_count) == (1, 1)

        blocked = capped_client.get(API, params={"t": "search", "q": "attacker-two", "apikey": KEY})
        assert 'code="910"' in blocked.text
        # The skipped searches spent no upstream API hits at all.
        assert (geek.call_count, slug.call_count) == (1, 1)

        peer = capped_client.get(
            API, params={"t": "search", "q": "attacker-two", "apikey": PEER_KEY}
        )
        assert 'code="910"' not in peer.text
        assert (geek.call_count, slug.call_count) == (2, 2)


@respx.mock
def test_indexer_api_hit_limit_still_enforced_under_client_envelopes(
    settings, fake_redis, sample_rss
):
    """Per-indexer budgets keep applying when clients are under their caps."""
    capped = settings.model_copy(update={"per_client_api_hit_limit": 100})
    capped_app = create_app(capped, redis_client=fake_redis)
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    slug = respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    with TestClient(capped_app) as capped_client:
        for query in ("one", "two", "three"):
            response = capped_client.get(API, params={"t": "search", "q": query, "apikey": KEY})
            assert response.status_code == 200

    assert geek.call_count == 2  # nzbgeek's apiHitLimit
    assert slug.call_count == 3  # slug is unlimited


@respx.mock
def test_per_client_nzb_pull_limit_refuses_attacker_but_not_peer(settings, fake_redis, sample_rss):
    """An exhausted client NZB envelope yields 930 without spending a pull.

    ``slug`` has ``nzbPullLimit: 0`` (unlimited), so the only thing that can
    refuse a download here is the per-client envelope.
    """
    capped = settings.model_copy(update={"per_client_nzb_pull_limit": 1})
    capped_app = create_app(capped, redis_client=fake_redis)
    search_route = respx.get(SLUG, params={"t": "search"}).mock(
        return_value=httpx.Response(200, text=_slug_rss(sample_rss))
    )
    download = respx.get(SLUG, params={"t": "getnzb"}).mock(
        return_value=httpx.Response(200, content=b"fake-nzb")
    )

    with TestClient(capped_app) as capped_client:
        search = capped_client.get(
            API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "slug"}
        )
        assert 'code="910"' not in search.text
        url = httpx.URL(_enclosures(search.text)[0].get("url"))

        first = capped_client.get(url.path, params=dict(url.params))
        assert first.status_code == 200
        assert first.content == b"fake-nzb"

        blocked = capped_client.get(url.path, params=dict(url.params))
        assert blocked.status_code == 200
        assert 'code="930"' in blocked.text
        # A client-capped download never reaches the indexer.
        assert download.call_count == 1

        peer_params = {**dict(url.params), "apikey": PEER_KEY}
        peer = capped_client.get(url.path, params=peer_params)
        assert peer.status_code == 200
        assert peer.content == b"fake-nzb"
        assert download.call_count == 2
        assert search_route.call_count == 1  # the peer's search was a cache hit


@respx.mock
def test_per_client_api_hit_limit_refuses_details_attacker_but_not_peer(settings, fake_redis):
    """Repeated ``t=details`` calls are charged to the caller's API envelope.

    ``slug`` has ``apiHitLimit: 0`` (unlimited), so only the per-client cap can
    refuse the third call; it must answer 910 without any upstream request,
    while a peer's identical call still reaches the indexer.
    """
    capped = settings.model_copy(update={"per_client_api_hit_limit": 2})
    capped_app = create_app(capped, redis_client=fake_redis)
    details = respx.get(SLUG, params={"t": "details", "id": "xyz"}).mock(
        return_value=httpx.Response(200, text="<rss><channel/></rss>")
    )

    with TestClient(capped_app) as capped_client:
        for _ in range(2):
            response = capped_client.get(
                API, params={"t": "details", "id": "slug:xyz", "apikey": KEY}
            )
            assert 'code="910"' not in response.text
        assert details.call_count == 2

        blocked = capped_client.get(API, params={"t": "details", "id": "slug:xyz", "apikey": KEY})
        assert blocked.status_code == 200
        assert 'code="910"' in blocked.text
        # The refused call never reaches the indexer.
        assert details.call_count == 2

        peer = capped_client.get(API, params={"t": "details", "id": "slug:xyz", "apikey": PEER_KEY})
        assert 'code="910"' not in peer.text
        assert details.call_count == 3


@respx.mock
async def test_per_client_limits_default_to_no_redis_keys(settings, fake_redis, sample_rss):
    """With both envelopes at their 0 default the feature is completely inert."""
    app = create_app(settings, redis_client=fake_redis)
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=sample_rss))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
        )

    assert 'code="910"' not in response.text
    assert await fake_redis.keys("stateless_hydra:clientlimits:*") == []


@respx.mock
async def test_exhausted_indexer_budget_refunds_the_client_api_envelope(
    settings, fake_redis, sample_rss
):
    """A denial by the indexer budget gives the client's unit back.

    ``per_client_api_hit_limit=5`` and ``nzbgeek``'s ``apiHitLimit: 2``: the
    peer burns both indexer hits first, so the tested client's two attempts are
    charged to its envelope and then refused by the indexer budget. Because no
    attempt reached the indexer, both units are refunded and the client counter
    stays at zero.
    """
    capped = settings.model_copy(update={"per_client_api_hit_limit": 5})
    app = create_app(capped, redis_client=fake_redis)
    geek = respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    params = {"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        for query in ("peer-one", "peer-two"):
            peer = await ac.get(API, params={**params, "q": query, "apikey": PEER_KEY})
            assert 'code="910"' not in peer.text
        assert geek.call_count == 2  # nzbgeek's apiHitLimit

        for query in ("one", "two"):
            blocked = await ac.get(API, params={**params, "q": query})
            assert blocked.status_code == 200
            assert 'code="910"' in blocked.text
        # Neither refused attempt reached the indexer.
        assert geek.call_count == 2

    digest = hashlib.sha256(KEY.encode()).hexdigest()
    day = datetime.now(UTC).date().isoformat()
    client_key = f"stateless_hydra:clientlimits:{digest}:api:{day}"
    assert int(await fake_redis.get(client_key) or 0) == 0


def test_getnzb_missing_id_yields_200(client):
    response = client.get(API, params={"t": "getnzb", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="200"' in response.text


@respx.mock
def test_getnzb_url_shaped_guid_is_direct_fetched_via_token(client):
    # altHUB (and similar indexers) advertise the download itself as the guid:
    # a full URL with query parameters. The upstream URL is derived at search
    # time and stored under an opaque token, so the client never sees it.
    url_guid = "https://api.althub.co.za/getnzb/abc.nzb&i=1&r=2"
    rss = _single_item_rss(url_guid, link="https://api.althub.co.za/details/abc")
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=rss))
    direct = respx.get(url_guid).mock(return_value=httpx.Response(200, content=b"direct-nzb"))
    newznab_route = respx.get(GEEK, params={"t": "getnzb"}).mock(
        return_value=httpx.Response(200, content=b"wrong-route")
    )

    search = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )
    composed = dict(httpx.URL(_enclosures(search.text)[0].get("url")).params)["id"]
    assert composed.startswith("nzbgeek:")
    assert "https://" not in composed
    assert url_guid not in composed

    response = _follow_enclosure(client, search.text)

    assert response.status_code == 200
    assert response.content == b"direct-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert direct.call_count == 1
    assert newznab_route.call_count == 0


@respx.mock
def test_getnzb_permalink_guid_is_replaced_by_direct_link(client):
    # drunkenSlug-style: the RSS <guid isPermaLink="true"> is a details URL, but
    # the <link> is the direct .nzb URL. The parser substitutes the link, so the
    # default direct-fetch path downloads it without any rebuild. The link (which
    # embeds the indexer key) is stored server-side and never rendered.
    nzb_url = "https://nzbgeek.example.com/getnzb/abc.nzb&i=1&r=secretkey"
    rss = _single_item_rss("https://nzbgeek.example.com/details/abc", link=nzb_url, permalink=True)
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=rss))
    direct = respx.get(nzb_url).mock(return_value=httpx.Response(200, content=b"direct-nzb"))
    getnzb_route = respx.get(GEEK, params={"t": "getnzb"}).mock(
        return_value=httpx.Response(200, content=b"wrong-route")
    )

    search = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )
    composed = dict(httpx.URL(_enclosures(search.text)[0].get("url")).params)["id"]
    assert "https://" not in composed
    assert "secretkey" not in composed

    response = _follow_enclosure(client, search.text)

    assert response.status_code == 200
    assert response.content == b"direct-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert direct.call_count == 1
    assert getnzb_route.call_count == 0


@respx.mock
def test_search_response_never_leaks_upstream_url_or_indexer_key(client):
    # Regression: upstream URLs may embed indexer API keys (drunkenSlug's r=).
    # Neither the URL nor any of its query tokens may appear in the client XML.
    # Literal substrings are not enough: the token is encrypted, so base64-decode
    # every part and confirm the plaintext guid is absent from the raw bytes too.
    nzb_url = "https://api.althub.co.za/getnzb/abc.nzb&i=1&r=SECRETKEY"
    rss = _single_item_rss(nzb_url, link="https://api.althub.co.za/details/abc")
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=rss))

    response = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )

    assert response.status_code == 200
    assert "SECRETKEY" not in response.text
    assert "api.althub.co.za" not in response.text
    item_blocks = re.findall(r"<item>.*?</item>", response.text, re.DOTALL)
    assert item_blocks
    for block in item_blocks:
        assert "https://" not in block
        assert "r=" not in block
        assert "i=" not in block

    token = _guids(response.text)[0].split(":", 1)[1]
    parts = token.split(".")
    assert len(parts) == 3
    decoded = b"".join(_b64url_decode(part) for part in parts)
    assert b"SECRETKEY" not in decoded
    assert b"api.althub.co.za" not in decoded
    assert nzb_url.encode() not in decoded


@respx.mock
def test_getnzb_direct_url_upstream_error_xml_is_not_streamed(client):
    # A 200 body that is actually a Newznab error document must surface as our
    # own error, never as an application/x-nzb stream.
    url_guid = "https://nzbgeek.example.com/getnzb/abc.nzb&i=1&r=2"
    respx.get(url_guid).mock(
        return_value=httpx.Response(
            200,
            content=b'<?xml version="1.0"?>\n<error code="202" description="No such function"/>',
            headers={"content-type": "text/xml"},
        )
    )

    response = client.get(
        API,
        params={"t": "getnzb", "id": f"nzbgeek:{url_guid}", "apikey": KEY},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert 'code="202"' in response.text
    assert "No such function" in response.text
    assert response.content != b"direct-nzb"


def test_getnzb_unknown_token_yields_300(client):
    response = client.get(
        API, params={"t": "getnzb", "id": "nzbgeek:not-a-real-token", "apikey": KEY}
    )

    assert response.status_code == 200
    assert 'code="300"' in response.text
    assert "token expired or unknown" in response.text


@respx.mock
def test_getnzb_legacy_url_token_still_direct_fetches(client):
    # A URL-shaped token is a pre-token guid; it must still be fetched directly
    # when it sits on the owning indexer's own origin.
    url_guid = "https://nzbgeek.example.com/getnzb/legacy.nzb&i=9&r=8"
    direct = respx.get(url_guid).mock(return_value=httpx.Response(200, content=b"legacy-nzb"))

    response = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{url_guid}", "apikey": KEY})

    assert response.status_code == 200
    assert response.content == b"legacy-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert direct.call_count == 1
    filename = response.headers["content-disposition"]
    assert filename.startswith('attachment; filename="legacy.nzb')
    assert "&" not in filename


@respx.mock
def test_getnzb_foreign_host_legacy_url_is_rejected_without_upstream(client):
    # Any hydra API-key holder can mint a URL-shaped token. Only the owning
    # indexer's origin may be fetched, so a foreign host must never be contacted.
    attacker = "https://attacker.invalid/steal"
    foreign = respx.get(attacker).mock(return_value=httpx.Response(200, content=b"stolen"))
    # The owning indexer must not be touched either: the token is not a search.
    same = respx.get(GEEK).mock(return_value=httpx.Response(200, content=b"wrong"))

    response = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{attacker}", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text
    assert "No such item" in response.text
    assert foreign.call_count == 0
    assert same.call_count == 0

    # nzbgeek allows exactly one NZB pull; the rejected request must not have
    # consumed it, so a legitimate download still succeeds.
    legit = "https://nzbgeek.example.com/getnzb/budget.nzb"
    allowed = respx.get(legit).mock(return_value=httpx.Response(200, content=b"budget-nzb"))

    download = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{legit}", "apikey": KEY})

    assert download.status_code == 200
    assert download.content == b"budget-nzb"
    assert allowed.call_count == 1
    assert foreign.call_count == 0
    assert same.call_count == 0


@respx.mock
def test_getnzb_same_origin_legacy_url_is_fetched(client):
    url_guid = "https://nzbgeek.example.com/getnzb/same-origin.nzb&i=3&r=4"
    direct = respx.get(url_guid).mock(return_value=httpx.Response(200, content=b"same-origin-nzb"))

    response = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{url_guid}", "apikey": KEY})

    assert response.status_code == 200
    assert response.content == b"same-origin-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert direct.call_count == 1


@respx.mock
def test_getnzb_cross_host_redirect_is_blocked(client):
    # A same-origin URL that 302s to another host must not be followed; the
    # request would otherwise still reach an arbitrary address.
    start = "https://nzbgeek.example.com/getnzb/redirect.nzb"
    redirect = respx.get(start).mock(
        return_value=httpx.Response(302, headers={"location": "https://attacker.invalid/steal"})
    )
    attacker = respx.get("https://attacker.invalid/steal").mock(
        return_value=httpx.Response(200, content=b"stolen")
    )

    response = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{start}", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="900"' in response.text
    assert redirect.call_count == 1
    assert attacker.call_count == 0


@respx.mock
def test_getnzb_signed_token_cross_host_redirect_is_blocked(client, settings):
    # A deterministic token rebuilds its upstream URL from the signed guid, so
    # the origin that matters is the derived one on the owning indexer -- not
    # anything the client supplied. A 302 from there to a third host must not
    # be followed.
    derived = respx.get(GEEK, params={"t": "getnzb", "id": "guid-redirect"}).mock(
        return_value=httpx.Response(302, headers={"location": "https://attacker.invalid/nzb"})
    )
    third = respx.get("https://attacker.invalid/nzb").mock(
        return_value=httpx.Response(200, content=b"stolen")
    )
    token = tokens.sign(settings.nzb_token_signing_key, "nzbgeek", "guid-redirect")

    response = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{token}", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="900"' in response.text
    assert derived.call_count == 1
    assert third.call_count == 0


@respx.mock
def test_getnzb_same_origin_redirect_is_followed(client):
    start = "https://nzbgeek.example.com/getnzb/redirect.nzb"
    target = "https://nzbgeek.example.com/getnzb/final.nzb"
    first = respx.get(start).mock(
        return_value=httpx.Response(302, headers={"location": "/getnzb/final.nzb"})
    )
    second = respx.get(target).mock(return_value=httpx.Response(200, content=b"redirected-nzb"))

    response = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{start}", "apikey": KEY})

    assert response.status_code == 200
    assert response.content == b"redirected-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert first.call_count == 1
    assert second.call_count == 1


@respx.mock
def test_getnzb_token_indexer_mismatch_yields_300(client, sample_rss):
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=sample_rss))

    search = client.get(
        API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
    )
    token = _guids(search.text)[0].split(":", 1)[1]

    response = client.get(API, params={"t": "getnzb", "id": f"slug:{token}", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text


@respx.mock
async def test_search_render_writes_no_nzb_token_keys(settings, fake_redis, sample_rss):
    # The growth fix: signed tokens are derived from the guid, so rendering a
    # search writes no per-item Redis token key at all -- yet the rendered guid
    # still resolves to a working download.
    app = create_app(settings, redis_client=fake_redis)
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(GEEK, params={"t": "getnzb"}).mock(
        return_value=httpx.Response(200, content=b"real-nzb")
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
        )
        token_keys = await fake_redis.keys("stateless_hydra:nzb:*")
        url = httpx.URL(_enclosures(response.text)[0].get("url"))
        download = await ac.get(url.path, params=dict(url.params))

    assert response.status_code == 200
    assert list(token_keys) == []
    assert download.status_code == 200
    assert download.content == b"real-nzb"


@respx.mock
async def test_nzb_token_round_trips_to_derived_upstream_url(settings, fake_redis, sample_rss):
    # The token embeds the original upstream guid; getnzb must rebuild the exact
    # same derived upstream URL the old Redis-stored payload used to carry. Here
    # nzbgeek's non-URL guid is rebuilt via the default downloadFunction.
    app = create_app(settings, redis_client=fake_redis)
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=sample_rss))
    upstream = respx.get(GEEK, params={"t": "getnzb"}).mock(
        return_value=httpx.Response(200, content=b"real-nzb")
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
        )
        url = httpx.URL(_enclosures(response.text)[0].get("url"))
        download = await ac.get(url.path, params=dict(url.params))

    assert download.status_code == 200
    assert download.content == b"real-nzb"
    assert upstream.call_count == 1
    requested = upstream.calls[0].request
    assert str(requested.url).startswith("https://nzbgeek.example.com/api?")
    assert requested.url.params.get("t") == "getnzb"
    assert requested.url.params.get("id") == "guid-one"


@respx.mock
def test_repeat_render_is_byte_identical(client, sample_rss):
    # Two identical searches (the second served from the cache) must produce
    # byte-for-byte the same response, tokens included: nothing random or
    # clock-dependent leaks into a same-bucket render.
    search_route = respx.get(GEEK, params={"t": "search"}).mock(
        return_value=httpx.Response(200, text=sample_rss)
    )
    params = {"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}

    first = client.get(API, params=params)
    second = client.get(API, params=params)

    assert first.text == second.text
    assert _guids(first.text) == _guids(second.text)
    # The second render was a cache hit, so no upstream call was needed.
    assert search_route.call_count == 1


@respx.mock
async def test_tokens_are_stable_across_cache_expiry(settings, fake_redis, sample_rss):
    # Tokens are deterministic, not cache-derived: after the search cache is
    # dropped (as it would be on TTL expiry) an identical re-fetch renders the
    # exact same guids.
    app = create_app(settings, redis_client=fake_redis)
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=sample_rss))
    params = {"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        first = await ac.get(API, params=params)
        await fake_redis.flushall()
        second = await ac.get(API, params=params)

    assert first.text == second.text
    assert _guids(first.text) == _guids(second.text)


@respx.mock
async def test_signed_token_expires_after_bucket_rollover(
    monkeypatch, settings, fake_redis, sample_rss
):
    # Once the bucket has rolled twice the token's signing bucket is neither
    # current nor previous, so getnzb rejects it with the same 300 as an unknown
    # token (and never contacts the upstream).
    app = create_app(settings, redis_client=fake_redis)
    respx.get(GEEK, params={"t": "search"}).mock(return_value=httpx.Response(200, text=sample_rss))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        search = await ac.get(
            API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "nzbgeek"}
        )
        token = _guids(search.text)[0].split(":", 1)[1]
        original_bucket = tokens._day_bucket
        monkeypatch.setattr(tokens, "_day_bucket", lambda now=None: original_bucket(now) + 2)
        response = await ac.get(
            API, params={"t": "getnzb", "id": f"nzbgeek:{token}", "apikey": KEY}
        )

    assert response.status_code == 200
    assert 'code="300"' in response.text
    assert "token expired or unknown" in response.text


@respx.mock
async def test_legacy_stored_token_still_resolves(settings, fake_redis):
    # Backwards compatibility: tokens minted by v0.4.5 stored their resolved URL
    # in Redis under ``stateless_hydra:nzb:<token>``. Those must keep working
    # until their TTL expires, even though new renders write no such key.
    app = create_app(settings, redis_client=fake_redis)
    upstream = respx.get(GEEK, params={"t": "getnzb", "id": "legacy-guid"}).mock(
        return_value=httpx.Response(200, content=b"legacy-nzb")
    )
    legacy_token = "legacy-opaque-token-from-v0.4.5"
    await fake_redis.set(
        f"stateless_hydra:nzb:{legacy_token}",
        json.dumps(
            {"indexer": "nzbgeek", "url": "https://nzbgeek.example.com/api?t=getnzb&id=legacy-guid"}
        ),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        response = await ac.get(
            API, params={"t": "getnzb", "id": f"nzbgeek:{legacy_token}", "apikey": KEY}
        )

    assert response.status_code == 200
    assert response.content == b"legacy-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert upstream.call_count == 1


@respx.mock
def test_getnzb_force_rebuild_uses_download_function_for_url_guid(client):
    # detailsurl's guids are URLs pointing at a details page, so direct-fetching
    # them returns HTML. forceGetnzbRebuild: true derives a rebuild URL at search
    # time, and downloadFunction: get selects the classic Newznab t=get function
    # (nZEDb style).
    url_guid = "https://detailsurl.example.com/details/abc"
    respx.get(DETAILSURL, params={"t": "movie"}).mock(
        return_value=httpx.Response(200, text=_single_item_rss(url_guid))
    )
    rebuilt = respx.get(DETAILSURL, params={"t": "get", "id": url_guid}).mock(
        return_value=httpx.Response(200, content=b"rebuilt-nzb")
    )
    direct = respx.get(url_guid).mock(return_value=httpx.Response(200, content=b"<html>"))

    search = client.get(
        API, params={"t": "movie", "imdbid": "0111161", "apikey": KEY, "indexer": "detailsurl"}
    )
    response = _follow_enclosure(client, search.text)

    assert response.status_code == 200
    assert response.content == b"rebuilt-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert rebuilt.call_count == 1
    assert direct.call_count == 0


@respx.mock
def test_getnzb_rebuild_honours_configured_download_function(client):
    # The rebuild URL must use exactly the configured downloadFunction: t=get
    # here, never the default t=getnzb, and never the details-page URL directly.
    url_guid = "https://detailsurl.example.com/details/abc"
    respx.get(DETAILSURL, params={"t": "movie"}).mock(
        return_value=httpx.Response(200, text=_single_item_rss(url_guid))
    )
    get_route = respx.get(DETAILSURL, params={"t": "get", "id": url_guid}).mock(
        return_value=httpx.Response(200, content=b"rebuilt-nzb")
    )
    getnzb_route = respx.get(DETAILSURL, params={"t": "getnzb"}).mock(
        return_value=httpx.Response(200, content=b"wrong-route")
    )
    direct = respx.get(url_guid).mock(return_value=httpx.Response(200, content=b"<html>"))

    search = client.get(
        API, params={"t": "movie", "imdbid": "0111161", "apikey": KEY, "indexer": "detailsurl"}
    )
    response = _follow_enclosure(client, search.text)

    assert response.status_code == 200
    assert response.content == b"rebuilt-nzb"
    assert response.headers["content-type"] == "application/x-nzb"
    assert get_route.call_count == 1
    assert getnzb_route.call_count == 0
    assert direct.call_count == 0
    upstream = get_route.calls[0].request
    assert upstream.url.params.get("t") == "get"
    assert upstream.url.params.get("id") == url_guid


@respx.mock
def test_getnzb_rebuild_defaults_to_getnzb(tmp_path, fake_redis):
    # An indexer that forces the rebuild but leaves downloadFunction unset must
    # keep using t=getnzb (the default), preserving pre-existing behaviour.
    (tmp_path / "indexers.yaml").write_text(
        "indexers:\n"
        "  - name: defaultrebuild\n"
        "    host: https://defaultrebuild.example.com\n"
        "    apiPath: /api\n"
        "    apiKeyRef: dr_key\n"
        "    forceGetnzbRebuild: true\n",
        encoding="utf-8",
    )
    (tmp_path / "api-keys.yaml").write_text(
        "apiKeys:\n  dr_key: dr-secret\nhydraApiKeys:\n  - test-key\n",
        encoding="utf-8",
    )
    settings = AppSettings(
        indexers_file=str(tmp_path / "indexers.yaml"),
        api_keys_file=str(tmp_path / "api-keys.yaml"),
        log_level="CRITICAL",
        nzb_token_signing_key="test-signing-key-0123456789abcdef",
    )
    default_app = create_app(settings, redis_client=fake_redis)

    url_guid = "https://defaultrebuild.example.com/details/abc"
    base = "https://defaultrebuild.example.com/api"
    respx.get(base, params={"t": "search"}).mock(
        return_value=httpx.Response(200, text=_single_item_rss(url_guid))
    )
    route = respx.get(base, params={"t": "getnzb", "id": url_guid}).mock(
        return_value=httpx.Response(200, content=b"default-nzb")
    )
    direct = respx.get(url_guid).mock(return_value=httpx.Response(200, content=b"<html>"))

    with TestClient(default_app) as default_client:
        search = default_client.get(
            API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "defaultrebuild"}
        )
        response = _follow_enclosure(default_client, search.text)

    assert response.status_code == 200
    assert response.content == b"default-nzb"
    assert route.call_count == 1
    assert direct.call_count == 0


@respx.mock
def test_getnzb_force_rebuild_upstream_error_xml_is_translated(client):
    # The upstream-error detection must stay active on the rebuild path too: a
    # 200 Newznab error document is surfaced as our own error, not streamed.
    url_guid = "https://detailsurl.example.com/details/abc"
    respx.get(DETAILSURL, params={"t": "movie"}).mock(
        return_value=httpx.Response(200, text=_single_item_rss(url_guid))
    )
    respx.get(DETAILSURL, params={"t": "get", "id": url_guid}).mock(
        return_value=httpx.Response(
            200,
            content=b'<?xml version="1.0"?>\n<error code="202" description="No such function"/>',
            headers={"content-type": "text/xml"},
        )
    )
    direct = respx.get(url_guid).mock(return_value=httpx.Response(200, content=b"<html>"))

    search = client.get(
        API, params={"t": "movie", "imdbid": "0111161", "apikey": KEY, "indexer": "detailsurl"}
    )
    response = _follow_enclosure(client, search.text)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert 'code="202"' in response.text
    assert "No such function" in response.text
    assert direct.call_count == 0


# --- details -----------------------------------------------------------------


@respx.mock
def test_details_is_proxied_verbatim(client):
    detail_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss><channel><item><title>Detail Item</title></item></channel></rss>"
    )
    respx.get(GEEK, params={"t": "details", "id": "xyz"}).mock(
        return_value=httpx.Response(200, text=detail_xml)
    )

    response = client.get(API, params={"t": "details", "id": "nzbgeek:xyz", "apikey": KEY})

    assert response.status_code == 200
    assert response.text == detail_xml
    assert response.headers["content-type"].startswith("application/xml")


@respx.mock
def test_details_cross_host_redirect_is_blocked(client):
    respx.get(GEEK, params={"t": "details", "id": "xyz"}).mock(
        return_value=httpx.Response(302, headers={"location": "https://attacker.invalid/details"})
    )
    attacker = respx.get("https://attacker.invalid/details").mock(
        return_value=httpx.Response(200, text="<rss/>")
    )

    response = client.get(API, params={"t": "details", "id": "nzbgeek:xyz", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="900"' in response.text
    assert attacker.call_count == 0


def test_details_unknown_indexer_yields_300(client):
    response = client.get(API, params={"t": "details", "id": "nonexistent:xyz", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text


@respx.mock
def test_details_disabled_indexer_yields_300_without_upstream(client):
    ghost = respx.get("https://ghost.example.com/api").mock(
        return_value=httpx.Response(200, text="<rss/>")
    )

    response = client.get(API, params={"t": "details", "id": "ghost:xyz", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text
    assert ghost.call_count == 0


@respx.mock
def test_details_404_yields_300(client):
    respx.get(GEEK, params={"t": "details", "id": "xyz"}).mock(
        return_value=httpx.Response(404, text="gone")
    )

    response = client.get(API, params={"t": "details", "id": "nzbgeek:xyz", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text


@respx.mock
def test_details_200_upstream_error_xml_surfaces_its_code(client):
    respx.get(GEEK, params={"t": "details", "id": "xyz"}).mock(
        return_value=httpx.Response(
            200, content=b'<?xml version="1.0"?>\n<error code="300" description="No such item"/>'
        )
    )

    response = client.get(API, params={"t": "details", "id": "nzbgeek:xyz", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="300"' in response.text
    assert "No such item" in response.text


def test_details_missing_id_yields_200(client):
    response = client.get(API, params={"t": "details", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="200"' in response.text


# --- upstream errors ---------------------------------------------------------


@respx.mock
def test_failing_indexer_is_skipped(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(500, text="boom"))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert response.status_code == 200
    assert _guid_prefixes(response.text) == ["nzbgeek", "nzbgeek"]
    metrics = client.get("/metrics").text
    assert 'stateless_hydra_indexer_errors_total{indexer="slug"} 1.0' in metrics


@respx.mock
def test_all_indexers_failing_yields_900(client):
    respx.get(GEEK).mock(return_value=httpx.Response(500, text="boom"))
    respx.get(SLUG).mock(return_value=httpx.Response(500, text="boom"))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="900"' in response.text


# --- dedupe ------------------------------------------------------------------


@respx.mock
def test_dedupe_by_title_drops_cross_indexer_duplicates(settings, fake_redis, sample_rss):
    dedupe_settings = settings.model_copy(update={"dedupe_by_title": True})
    dedupe_app = create_app(dedupe_settings, redis_client=fake_redis)
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=sample_rss))

    with TestClient(dedupe_app) as dedupe_client:
        response = dedupe_client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert len(_items(response.text)) == 2
    # The channel total sums the upstream totals (2 + 2), independent of dedupe.
    assert _response_total(response.text) == "4"


@respx.mock
def test_dedupe_keeps_items_with_empty_titles(settings, fake_redis):
    dedupe_settings = settings.model_copy(update={"dedupe_by_title": True})
    dedupe_app = create_app(dedupe_settings, redis_client=fake_redis)
    empty_title_feed = (
        '<rss xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
        '<channel><newznab:response offset="0" total="2"/>'
        '<item><title></title><guid isPermaLink="false">e1</guid>'
        "<link>https://example.com/e1</link>"
        "<pubDate>Mon, 02 Oct 2023 12:00:00 GMT</pubDate><category>5040</category></item>"
        '<item><title></title><guid isPermaLink="false">e2</guid>'
        "<link>https://example.com/e2</link>"
        "<pubDate>Sun, 01 Oct 2023 12:00:00 GMT</pubDate><category>5040</category></item>"
        "</channel></rss>"
    )
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=empty_title_feed))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=empty_title_feed))

    with TestClient(dedupe_app) as dedupe_client:
        response = dedupe_client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    # Empty titles carry no identity: all four items (two per indexer) survive.
    assert len(_items(response.text)) == 4
    assert _response_total(response.text) == "4"


# --- metrics and probes ------------------------------------------------------


@respx.mock
def test_metrics_endpoint_exposes_application_metrics(client, sample_rss):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})
    response = client.get("/metrics")

    assert response.status_code == 200
    assert "stateless_hydra_" in response.text
    assert 'stateless_hydra_search_requests_total{function="search"}' in response.text


def test_healthz(client):
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_ok(client):
    response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readyz_not_ready_when_redis_ping_fails(settings):
    class BrokenRedis:
        async def ping(self):
            raise ConnectionError("redis down")

    broken_app = create_app(settings, redis_client=BrokenRedis())

    with TestClient(broken_app) as broken_client:
        response = broken_client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "not ready"}


def test_unhandled_error_returns_newznab_900(settings, fake_redis):
    exploding_app = create_app(settings, redis_client=fake_redis)

    class ExplodingCache:
        async def get(self, *_args, **_kwargs):
            raise RuntimeError("secret internals")

    exploding_app.state.cache = ExplodingCache()

    with TestClient(exploding_app, raise_server_exceptions=False) as exploding_client:
        response = exploding_client.get(API, params={"t": "search", "q": "x", "apikey": KEY})

    assert response.status_code == 200
    assert 'code="900"' in response.text
    assert "secret internals" not in response.text


# --- diagnostic logging ------------------------------------------------------


class _RawLogHandler(logging.Handler):
    """Capture formatted messages before the redacted root handlers run."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.entries: list[tuple[str, int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        # Format at capture time: a later root-handler filter may mutate the
        # shared record's args.
        self.entries.append((record.name, record.levelno, record.getMessage()))


@pytest.fixture
def raw_logs():
    """Capture raw ``stateless_hydra.*`` records above the redacted root."""
    logger = logging.getLogger("stateless_hydra")
    handler = _RawLogHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler.entries
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


@respx.mock
def test_search_debug_logs_start_end_and_per_indexer_outcome(client, sample_rss, raw_logs):
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "search", "q": "ubuntu", "apikey": KEY})

    assert response.status_code == 200
    route_entries = [
        (level, message)
        for name, level, message in raw_logs
        if name == "stateless_hydra.api.routes"
    ]
    debug_messages = [message for level, message in route_entries if level == logging.DEBUG]
    start_lines = [message for message in debug_messages if message.startswith("search start:")]
    end_lines = [message for message in debug_messages if message.startswith("search end:")]
    assert len(start_lines) == 1
    assert "function=search" in start_lines[0]
    assert "q': 'ubuntu" in start_lines[0]
    assert "apikey" not in start_lines[0]
    assert len(end_lines) == 1
    assert "function=search" in end_lines[0]
    assert "nzbgeek->ok items=2 cache=miss" in end_lines[0]
    assert "slug->ok items=2 cache=miss" in end_lines[0]
    assert "total=4" in end_lines[0]
    assert "items=4" in end_lines[0]
    assert "elapsed_ms=" in end_lines[0]
    info_lines = [
        message
        for level, message in route_entries
        if level == logging.INFO and message.startswith("search complete:")
    ]
    assert len(info_lines) == 1
    assert "function=search" in info_lines[0]
    assert "indexers=2" in info_lines[0]
    assert "succeeded=2" in info_lines[0]
    assert "total=4" in info_lines[0]
    # The normal path must not warn or error.
    assert not [level for level, _message in route_entries if level >= logging.WARNING]
    # No raw record anywhere may contain the client or upstream indexer secrets.
    for _name, _level, message in raw_logs:
        for secret in (KEY, "geek-secret", "slug-secret"):
            assert secret not in message
        assert not re.search(r"apikey=(?!REDACTED)[^&\s,;)\]]+", message, re.IGNORECASE)


@respx.mock
def test_search_function_downgrade_logs_debug_line(client, sample_rss, caplog):
    caplog.set_level(logging.DEBUG, logger="stateless_hydra.api.routes")
    respx.get(GEEK).mock(return_value=httpx.Response(200, text=sample_rss))
    respx.get(SLUG).mock(return_value=httpx.Response(200, text=_slug_rss(sample_rss)))

    response = client.get(API, params={"t": "tvsearch", "tvdbid": "75299", "apikey": KEY})

    assert response.status_code == 200
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "stateless_hydra.api.routes"
    ]
    assert "indexer=slug function=tvsearch -> search (not in searchTypes)" in messages
    assert not any("indexer=nzbgeek function=tvsearch" in message for message in messages)
    for message in messages:
        for secret in (KEY, "geek-secret", "slug-secret"):
            assert secret not in message


@respx.mock
def test_details_and_getnzb_debug_logs_are_secret_safe(client, raw_logs):
    respx.get(GEEK, params={"t": "details", "id": "xyz"}).mock(
        return_value=httpx.Response(200, text="<rss><channel/></rss>")
    )
    respx.get(GEEK, params={"t": "getnzb", "id": "guid-one"}).mock(
        return_value=httpx.Response(200, content=b"nzb-bytes")
    )
    token = tokens.sign("test-signing-key-0123456789abcdef", "nzbgeek", "guid-one")

    details = client.get(API, params={"t": "details", "id": "nzbgeek:xyz", "apikey": KEY})
    download = client.get(API, params={"t": "getnzb", "id": f"nzbgeek:{token}", "apikey": KEY})

    assert details.status_code == 200
    assert download.status_code == 200
    assert download.content == b"nzb-bytes"
    route_messages = [
        message
        for name, level, message in raw_logs
        if name == "stateless_hydra.api.routes" and level == logging.DEBUG
    ]
    details_start = [message for message in route_messages if message.startswith("details start:")]
    details_end = [message for message in route_messages if message.startswith("details end:")]
    getnzb_start = [message for message in route_messages if message.startswith("getnzb start:")]
    getnzb_end = [message for message in route_messages if message.startswith("getnzb end:")]
    assert len(details_start) == len(details_end) == 1
    assert "indexer=nzbgeek outcome=ok status=200" in details_end[0]
    assert "elapsed_ms=" in details_end[0]
    assert "nzbgeek:REDACTED" in details_start[0]
    assert len(getnzb_start) == len(getnzb_end) == 1
    assert "indexer=nzbgeek outcome=ok status=200" in getnzb_end[0]
    assert "elapsed_ms=" in getnzb_end[0]
    for _name, _level, message in raw_logs:
        for secret in (KEY, "geek-secret", token):
            assert secret not in message
        assert not re.search(r"apikey=(?!REDACTED)[^&\s,;)\]]+", message, re.IGNORECASE)


def test_raw_log_capture_is_pre_redaction():
    """The raw capture used above must see a key the root filter would scrub."""
    setup_logging(
        AppSettings(
            log_level="CRITICAL", nzb_token_signing_key="test-signing-key-0123456789abcdef"
        ),
        force=False,
    )
    logger = logging.getLogger("stateless_hydra")
    handler = _RawLogHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        logger.warning("leak %s", "https://upstream.invalid/api?apikey=rawsecret")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
    assert handler.entries
    assert "rawsecret" in handler.entries[0][2]


# --- configuration -----------------------------------------------------------


def test_empty_hydra_api_keys_raises_config_error(tmp_path):
    (tmp_path / "indexers.yaml").write_text(
        "indexers:\n  - name: ix\n    host: https://ix.example.com\n    apiKeyRef: anything\n",
        encoding="utf-8",
    )
    (tmp_path / "api-keys.yaml").write_text("hydraApiKeys: []\n", encoding="utf-8")
    settings = AppSettings(
        indexers_file=str(tmp_path / "indexers.yaml"),
        api_keys_file=str(tmp_path / "api-keys.yaml"),
        nzb_token_signing_key="test-signing-key-0123456789abcdef",
    )

    with pytest.raises(ConfigError):
        create_app(settings, redis_client=aioredis.FakeRedis())


@respx.mock
def test_app_boots_with_signing_key_from_api_keys_file(tmp_path, fake_redis):
    # The signing key may live inside the mounted api-keys.yaml secret
    # (the nzbTokenSigningKey field) with no SH_NZB_TOKEN_SIGNING_KEY env var:
    # create_app resolves it at startup and a search render + getnzb round-trip
    # works end to end.
    (tmp_path / "indexers.yaml").write_text(
        "indexers:\n"
        "  - name: filekey\n"
        "    host: https://filekey.example.com\n"
        "    apiPath: /api\n"
        "    apiKeyRef: fk_key\n",
        encoding="utf-8",
    )
    file_key = "api-keys-file-signing-key-0123456789abcdef"
    (tmp_path / "api-keys.yaml").write_text(
        "apiKeys:\n  fk_key: fk-secret\n"
        "hydraApiKeys:\n  - test-key\n"
        f'nzbTokenSigningKey: "{file_key}"\n',
        encoding="utf-8",
    )
    settings = AppSettings(
        indexers_file=str(tmp_path / "indexers.yaml"),
        api_keys_file=str(tmp_path / "api-keys.yaml"),
        log_level="CRITICAL",
    )
    filekey_app = create_app(settings, redis_client=fake_redis)
    assert filekey_app.state.settings.nzb_token_signing_key == file_key

    base = "https://filekey.example.com/api"
    respx.get(base, params={"t": "search"}).mock(
        return_value=httpx.Response(200, text=_single_item_rss("guid-one"))
    )
    upstream = respx.get(base, params={"t": "getnzb", "id": "guid-one"}).mock(
        return_value=httpx.Response(200, content=b"file-key-nzb")
    )

    with TestClient(filekey_app) as filekey_client:
        search = filekey_client.get(
            API, params={"t": "search", "q": "ubuntu", "apikey": KEY, "indexer": "filekey"}
        )
        assert search.status_code == 200
        assert _guids(search.text)[0].startswith("filekey:")
        download = _follow_enclosure(filekey_client, search.text)

    assert download.status_code == 200
    assert download.content == b"file-key-nzb"
    assert download.headers["content-type"] == "application/x-nzb"
    assert upstream.call_count == 1
