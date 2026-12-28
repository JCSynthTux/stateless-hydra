# stateless-hydra

**A stateless, Kubernetes-native replacement for the nzbhydra2 external API.**

stateless-hydra emulates the nzbhydra2 external API — the Newznab/Torznab HTTP
interface that Sonarr, Radarr, Lidarr, Readarr and similar tools already
speak — but implements it as a stateless proxy/aggregator. It queries multiple
Usenet indexers, normalizes and merges their results, and exposes a single
Newznab endpoint to clients. There is no WebUI and no local database: all
runtime state lives in Redis.

> This project is under active development. The configuration, deployment and
> container contracts below are stable; refer to `AGENTS.md` for the full
> project rules.

## Features

- **Stateless** — no sqlite, no local files, no database. Every pod can be
  killed and recreated at any time, and horizontally scaled.
- **Redis-backed cache and limits** — search responses are cached in Redis and
  the per-indexer daily budgets live there too, so limits are shared across
  replicas.
- **Per-indexer daily limits** — separate API-hit and NZB-pull budgets, each
  with a configurable reset time and IANA timezone (default `00:00` UTC).
  `0` means unlimited.
- **Configuration as data** — app and indexer settings are read from YAML
  ConfigMaps; credentials come only from a Secret. Environment variables
  prefixed with `SH_` override file values.
- **Configurable User-Agent** — set globally, because some indexers rate-limit
  or block unknown agents.
- **Global and per-indexer proxies** — route all indexer traffic through an
  HTTP(S) or SOCKS5 proxy, or override it for a single indexer.
- **Prometheus metrics** — counters and histograms under the `stateless_hydra_`
  prefix, scraped from `/metrics`.
- **Newznab/Torznab compatible** — `caps`, `search`, `tvsearch`, `movie`,
  `music`, `book`, `details` and `getnzb`, in XML and JSON.
- **No WebUI** — it is an API, not an application. Configure it with files.

## Architecture

```mermaid
flowchart LR
    C["Sonarr · Radarr · Lidarr<br/>any Newznab client"]
    M["Prometheus"]

    subgraph HYDRA["stateless-hydra — stateless pods × N"]
        H["auth · fan-out · merge · dedupe<br/>daily limits · deterministic encrypted<br/>NZB tokens · /metrics"]
    end

    subgraph STATE["Shared state"]
        R[("Redis — search cache<br/>daily limit counters")]
    end

    P["optional proxy<br/>http / https / socks5"]
    I["Usenet indexers<br/>Newznab / Torznab<br/>NZBgeek · altHUB · drunkenSlug · …"]

    C -- "Newznab/Torznab HTTP<br/>port 5076 · /api?apikey=…" --> H
    H <-- "cache + limits<br/>shared across replicas" --> R
    H -- "concurrent fan-out<br/>per-indexer keys · UA · timeouts" --> P
    P -- "searches and getnzb NZB pulls" --> I
    M -- "scrape /metrics (port 5076)" --> H
```

- Clients authenticate against **hydra API keys** (`hydraApiKeys`).
- stateless-hydra fans a search out **concurrently** to the **enabled indexers**
  that support the requested function, using each indexer's own API key
  (`apiKeys`); total latency tracks the slowest indexer rather than their sum.
- Results are merged, optionally de-duplicated and cached in Redis.
- `getnzb` downloads are routed back to the owning indexer via the composed
  guid (`<indexer>:<token>`), resolved statelessly (no Redis lookup).

## Quickstart (Docker Compose)

The repo ships `docker-compose.yml` plus example config in `config/`.

1. Edit the example config files. The shipped `config/api-keys.yaml` is
   fail-closed: every `CHANGE_ME` value, the empty `hydraApiKeys` list, and the
   short signing key must be replaced before the app will boot.
   ```sh
   $EDITOR config/indexers.yaml   # add your indexers
   $EDITOR config/api-keys.yaml   # add real indexer keys + a hydra API key
   ```
   Then generate the NZB token signing key and paste it over the
   `nzbTokenSigningKey` placeholder in `config/api-keys.yaml` (a random secret
   of at least 32 characters):
   ```sh
   openssl rand -hex 32
   ```
2. Start the stack:
   ```sh
   docker compose up --build
   ```
3. Verify:
   ```sh
   curl -s "http://localhost:5076/healthz"
   curl -s "http://localhost:5076/api?t=caps&apikey=YOUR_HYDRA_API_KEY"
   ```

The `app` service mounts `./config` read-only at `/config` and talks to the
`redis` service with no persistence (everything in Redis is cache or daily
counters). Point Sonarr/Radarr at `http://localhost:5076/api` with one of the
`hydraApiKeys` values as the API key.

The app requires an NZB token signing key (a random secret of at least 32
characters) to sign download tokens; it reads it from the `nzbTokenSigningKey`
field of the mounted `config/api-keys.yaml`. `docker-compose.yml` therefore
injects no signing-key environment variable — Compose users edit that file.
Setting `SH_NZB_TOKEN_SIGNING_KEY` in the environment overrides the file value.
Reuse the same key across restarts and replicas.

## Kubernetes quickstart

Manifests live in `k8s/` and are wired together with Kustomize:

```sh
kubectl apply -k k8s/
```

Before doing so:

1. Fill in `k8s/secret-api-keys.yaml` — the two `apiKeys` values, at least one
   real `hydraApiKeys` entry (the list ships empty), and `nzbTokenSigningKey` (a
   random ≥32-character secret for signing download tokens, a field inside the
   secret's `api-keys.yaml`; generate one with `openssl rand -hex 32`) — or,
   better, manage that Secret with External Secrets, SOPS/sealed-secrets, or a
   cloud secret manager. The template is fail-closed: startup is refused while
   a `CHANGE_ME` placeholder, an empty `hydraApiKeys` list, or a short signing
   key remains. **Never commit real keys.**
2. Replace the example indexers in `k8s/configmap-indexers.yaml`.
3. Point Redis at your own endpoint by editing `redis_url` in
   `k8s/configmap-app.yaml` (the Service name in `k8s/redis.yaml` by default).
   For a managed/external Redis, drop `k8s/redis.yaml` and update that value.
   Do **not** set `SH_REDIS_URL` on the Deployment unless you intend it to
   override the ConfigMap.

The Deployment mounts the three config files as read-only sub-paths at
`/config/app.yaml`, `/config/indexers.yaml` and `/config/api-keys.yaml`. The NZB
token signing key arrives inside the mounted `api-keys.yaml` (the
`nzbTokenSigningKey` field of the `stateless-hydra-api-keys` Secret), so no
`SH_*` secret environment variables are set on the Deployment. It runs as
non-root with a read-only root filesystem (an `emptyDir` is mounted at `/tmp`),
and exposes `livenessProbe`/`startupProbe` on `/healthz` and `readinessProbe` on
`/readyz`.

### Troubleshooting: `/readyz` returns 503

If `/readyz` returns `503` and the logs say `Name or service not known`, the
app cannot resolve/reach Redis. Check that `redis_url` in the app-config
ConfigMap (`k8s/configmap-app.yaml`) matches your Redis Service DNS name.
Remember that `SH_*` environment variables override the config file, so do
**not** set `SH_REDIS_URL` on the Deployment unless you mean it to win; the
ConfigMap is the single source of truth in Kubernetes.

## Configuration reference

stateless-hydra reads three YAML files. Paths default to `/config/*.yaml` and
can be overridden with `SH_APP_CONFIG`, `SH_INDEXERS_FILE` and
`SH_API_KEYS_FILE`.

### `app.yaml` — application settings

Every key is optional; defaults are shown. Environment variables (`SH_*`)
override file values. The signing key is normally read from `api-keys.yaml`;
a value here (or `SH_NZB_TOKEN_SIGNING_KEY`) is an optional **override**.

| Key | Default | Env var | Description |
| --- | --- | --- | --- |
| `log_level` | `INFO` | `SH_LOG_LEVEL` | Log verbosity (`DEBUG`…`CRITICAL`). |
| `user_agent` | `stateless-hydra/0.1.0` | `SH_USER_AGENT` | User-Agent sent to indexers. |
| `redis_url` | `redis://localhost:6379/0` | `SH_REDIS_URL` | Redis backing store URL. |
| `cache_ttl_seconds` | `900` | `SH_CACHE_TTL_SECONDS` | Default search cache TTL; `0` disables caching. |
| `dedupe_by_title` | `false` | `SH_DEDUPE_BY_TITLE` | Collapse identical titles across indexers. |
| `max_results_per_indexer` | `100` | `SH_MAX_RESULTS_PER_INDEXER` | Max results requested per indexer. Must be `1`–`1000` (the feed parser's per-page cap); a higher value is rejected at startup. |
| `max_upstream_body_mib` | `16` (MiB) | `SH_MAX_UPSTREAM_BODY_MIB` | Hard ceiling, in MiB, on the body buffered from any single upstream response (searches, details and NZB payloads, including every redirect hop). Must be `> 0`. A larger response is abandoned: on a search the indexer is skipped; on details/getnzb it becomes Newznab error `900` (`Unknown error`). |
| `per_client_api_hit_limit` | `0` | `SH_PER_CLIENT_API_HIT_LIMIT` | Daily per-client cap on indexer API hits, on top of the per-indexer budgets. `0` = unlimited. Must be `>= 0`. Counted per UTC day and keyed by a SHA-256 hash of the client's API key. When a client exhausts it, its searches skip every indexer (`910` when nothing else answers) without spending the indexer budget. See [How limits work](#how-limits-work). |
| `per_client_nzb_pull_limit` | `0` | `SH_PER_CLIENT_NZB_PULL_LIMIT` | Daily per-client cap on NZB pulls, on top of the per-indexer budgets. `0` = unlimited. Must be `>= 0`. Exhausting it makes the client's `getnzb` return `930` without spending the indexer's pull budget. See [How limits work](#how-limits-work). |
| `global_proxy_url` | unset | `SH_GLOBAL_PROXY_URL` | Default proxy for indexer requests: `http://`, `https://`, `socks5://` (or `socks5h://`). |
| `host` | `0.0.0.0` | `SH_HOST` | Bind interface. |
| `port` | `5076` | `SH_PORT` | Bind port (nzbhydra2's default). |
| `public_base_url` | unset | `SH_PUBLIC_BASE_URL` | Optional externally reachable base URL, e.g. `https://hydra.example.com` behind an ingress. When set, advertised download links are built from it instead of the request's `Host` header, so a client cannot steer them. It is a URL **prefix**, not a full URL of this app: the request path (`/api`) is appended, so a path-bearing value such as `https://host/api` yields links like `https://host/api/api?...`. A host-only base is recommended (add a path prefix only when your ingress strips it). Must be an absolute `http://`/`https://` URL with a host; a query, fragment, userinfo, or invalid port is rejected. Trailing slashes are stripped. |
| `app_config` | `/config/app.yaml` | `SH_APP_CONFIG` | Path to this file. |
| `indexers_file` | `/config/indexers.yaml` | `SH_INDEXERS_FILE` | Path to the indexers file. |
| `api_keys_file` | `/config/api-keys.yaml` | `SH_API_KEYS_FILE` | Path to the secrets file. |
| `nzb_token_signing_key` | *(unset)* | `SH_NZB_TOKEN_SIGNING_KEY` | Optional **override** for the HMAC key that signs NZB download tokens. When unset, the `nzbTokenSigningKey` field of `api-keys.yaml` is used; the app refuses to start if neither provides ≥32 characters. See [NZB download resolution](#nzb-download-resolution). |

An NZB token signing key of at least 32 characters is required, resolved with
this precedence: `nzb_token_signing_key` in this file or
`SH_NZB_TOKEN_SIGNING_KEY` (override) → the `nzbTokenSigningKey` field of the
mounted `api-keys.yaml` secret file → fail fast with a clear error. The shipped
Kubernetes manifests keep the key inside the `stateless-hydra-api-keys` Secret's
`api-keys.yaml` (see [api-keys.yaml](#api-keysyaml--secrets)). `app.yaml` ships
as a non-secret ConfigMap, so prefer the secret file or the environment over
committing a real key here. All replicas must share the same key, and rotating
it invalidates every outstanding download token.

Proxy URLs are passed straight to httpx, which supports `http://`, `https://`,
`socks5://` and `socks5h://`. SOCKS support is compiled into the image via the
`httpx[socks]` extra (socksio), so the same schemes work for both
`global_proxy_url` and per-indexer `proxyUrl`.

### `indexers.yaml` — indexer definitions

Top-level shape: `{ indexers: [ ... ] }`.

| Key | Default | Description |
| --- | --- | --- |
| `name` | *(required)* | Unique indexer id used in logs, metrics and guids. Must not contain `:`. |
| `enabled` | `true` | Whether this indexer participates in searches. |
| `host` | *(required)* | Scheme + host, no trailing slash, e.g. `https://api.nzbgeek.info`. |
| `apiPath` | `/api` | API path on the indexer. |
| `apiKeyRef` | *(required)* | Name looked up in `apiKeys` in `api-keys.yaml`. |
| `apiHitLimit` | `0` | Daily search-request budget; `0` = unlimited. |
| `nzbPullLimit` | `0` | Daily NZB-download budget; `0` = unlimited. |
| `resetTime` | `00:00` | Daily reset time, strict `HH:MM` 24-hour. |
| `resetTimezone` | `UTC` | IANA timezone for `resetTime` (validated). |
| `timeoutSeconds` | `30.0` | Upstream request timeout. |
| `cacheTtlSeconds` | `null` | Per-indexer cache TTL; `null` = global default, `<= 0` disables. |
| `searchTypes` | `["search", "tvsearch", "movie", "music", "book"]` | Any of `search`, `tvsearch`, `movie`, `music`, `book`. |
| `categories` | `null` (all) | List of Newznab category ids to search. |
| `proxyUrl` | `null` | Per-indexer proxy; overrides `global_proxy_url` (same supported schemes). |
| `forceGetnzbRebuild` | `false` | Force the rebuild path (`t=<downloadFunction>&id=<guid>`) even when the guid is a URL. Set `true` when a URL-shaped guid points at a details page rather than the `.nzb` (see [NZB download resolution](#nzb-download-resolution)). |
| `downloadFunction` | `getnzb` | Upstream Newznab function used by the rebuild path: `getnzb` (standard) or `get` (classic Newznab, implemented by nZEDb indexers such as drunkenSlug/altHUB). See [NZB download resolution](#nzb-download-resolution). |

**Reset semantics.** A fresh daily counter is used for each indexer. The
counter key includes the current date *in the indexer's `resetTimezone`*, so
the new day begins at `resetTime` in that timezone (default `00:00` UTC). A
limit of `0` means unlimited but usage is still counted for metrics.

### `api-keys.yaml` — secrets

> **This file contains secrets. In production it is a Kubernetes Secret
> mounted at `/config/api-keys.yaml`, and it must never be committed with real
> values.** The checked-in copy has `CHANGE_ME` placeholders only, and those
> placeholders intentionally fail startup: any `apiKeys` value that is
> `CHANGE_ME` (or starts with it, case-insensitive) is rejected, and
> `hydraApiKeys` ships empty. Replace every placeholder before booting.

| Key | Shape | Description |
| --- | --- | --- |
| `apiKeys` | `{ref: "real-key"}` | Maps each indexer's `apiKeyRef` to its real API key. Values left at `CHANGE_ME` (or starting with it) are rejected at startup. |
| `hydraApiKeys` | `["key", ...]` | API keys clients present to `/api` and the only authentication factor there. Must contain at least one entry (the app refuses to start otherwise); placeholder values are rejected. |
| `nzbTokenSigningKey` | `"≥32-char secret"` | HMAC key that signs NZB download tokens. Required unless overridden by `nzb_token_signing_key`/`SH_NZB_TOKEN_SIGNING_KEY`; the app fails fast at startup if no source provides ≥32 characters. |

In Kubernetes this Secret (`stateless-hydra-api-keys`) carries
`nzbTokenSigningKey` as a field **inside** the mounted `api-keys.yaml`, so no
separate environment variable is needed (see [NZB download
resolution](#nzb-download-resolution)). Setting `SH_NZB_TOKEN_SIGNING_KEY` in
the environment overrides the file value.

## How limits work

Each enabled indexer has two independent, daily, Redis-backed budgets:

- **API hits** (`apiHitLimit`) — one unit per search request sent to the
  indexer.
- **NZB pulls** (`nzbPullLimit`) — one unit per NZB download served from the
  indexer.

When an indexer reaches a limit it is **skipped until its configured reset
time**, so a single exhausted indexer does not break searches as long as
others still have budget. When a client requests a download from an indexer
whose pull budget is exhausted, the API responds with Newznab error
**`930` (Download limit reached)**. When a search cannot be served because
every candidate indexer is out of API-hit budget, it responds with **`910`
(API hit limit reached)**. Because the counters live in Redis, all replicas
share one budget — adding pods does not multiply it.

Those budgets are shared by every client, so an operator can additionally give
each client its own daily envelope with `per_client_api_hit_limit` and
`per_client_nzb_pull_limit` (`0`, the default, means unlimited and writes no
keys). One unit is charged per upstream API hit (only a cache miss costs one)
and per NZB pull served; a request the indexer's own budget then refuses is
refunded, so the envelope counts only attempts that actually reached an
indexer. The envelope resets at **00:00 UTC**, independently of the indexers'
`resetTime`/`resetTimezone`, and its Redis key carries a SHA-256 digest of the
client's API key rather than the key itself:

```
stateless_hydra:clientlimits:<sha256(apikey)>:<api|nzb>:<YYYY-MM-DD>
```

A client that is out of API hits has every indexer skipped for it exactly as if
the indexers were exhausted (so a search with no other answer becomes `910`),
and a client out of NZB pulls gets `930`. Crucially, the per-client check
happens **before** the indexer budget is charged, so one noisy client cannot
drain a shared budget and starve its peers until the indexer's reset.

Limits are enforced by incrementing the counter first and comparing afterwards:
a request over the limit rolls its own increment back, so the stored count never
ends a window above the limit. The design admits exactly `limit` hits; a
rejected caller transiently raises the raw counter until its own `DECR` lands,
so the counter can momentarily exceed the limit by the number of in-flight
rejected callers and always settles back to the limit. No extra hit is admitted.

## NZB download resolution

A search result carries a **composed guid** of the form `INDEXER:TOKEN`. When a
client requests `t=getnzb&id=INDEXER:TOKEN`, stateless-hydra resolves the
download from the owning indexer. The token is a **deterministic, signed and
encrypted** encoding of the result's original upstream guid, so **no upstream
URL — and no indexer API key** — is ever sent to the client. Nothing is stored
server-side: rendering the same search twice produces byte-identical tokens and
writes no Redis keys.

At download time, stateless-hydra derives the upstream URL from the recovered
guid:

- **URL-shaped guid** (`http(s)://…`) with `forceGetnzbRebuild: false`
  (the default) → the URL *is* the download (altHUB-style `.nzb` URLs, and nZEDb
  indexers such as drunkenSlug whose permalink `<link>` is the `.nzb` URL).
- **Otherwise** → the download is rebuilt as
  `t=<downloadFunction>&id=<guid>` against the indexer's API.

**Origin pinning.** Every download is fetched with a single pinned origin,
`(scheme, authority)`: the owning indexer's configured `host` for the rebuilt
path, and the guid's own scheme+authority for a URL-shaped guid fetched
directly. Redirects during a download (and during a `t=details` fetch) are
re-validated **per hop** against that pinned origin, so a hostile or
compromised upstream cannot bounce the proxy onto another host; a cross-origin
hop is refused and the request becomes Newznab error `900` (Unknown error).
Each hop's body is also capped by `max_upstream_body_mib`.

**Advertised download links.** Every result's `<link>` and `<enclosure>` point
back at this proxy's own `/api?t=get&id=…` URL. By default that URL is built
from the request's `Host` header. Set `public_base_url` (for example your
ingress hostname) to build it from a fixed configured base instead, so the
links are independent of the client-supplied `Host` header — important in front
of any caching intermediary. `public_base_url` is a URL **prefix**: the request
path (`/api`) is appended, so keep it host-only (a value like
`https://host/api` produces `https://host/api/api?...`).

The token is derived per `(indexer, original guid)` with an HMAC-based
encrypt-then-MAC construction keyed by the signing key (below), and is bound
to a rolling daily time bucket. `t=getnzb` verifies the token against the
indexer named in the composed guid and rebuilds the upstream URL from the
recovered guid — no lookup and no shared state. A token is accepted for the
**current and previous day bucket** (roughly 24–48 h), so a link minted just
before the daily rollover keeps working for a full day. Missing, malformed,
expired or wrong-indexer tokens return Newznab error `300`.

**Signing key.** At least 32 characters, resolved in this precedence order:
`SH_NZB_TOKEN_SIGNING_KEY` (or `nzb_token_signing_key` in `app.yaml`) as an
override, then the `nzbTokenSigningKey` field of the mounted `api-keys.yaml`
secret file. The app refuses to start if neither source provides one. In the
shipped manifests the key lives inside the `stateless-hydra-api-keys` Secret's
`api-keys.yaml`, never in `app.yaml` or a ConfigMap. All replicas must share the
same key, so any replica can serve any token. Rotating the key invalidates every
outstanding token — clients must re-run their search.

**Grab counting.** Every NZB fetched from an indexer consumes one unit of that
indexer's daily `nzbPullLimit`, and repeated grabs of the same token each count
again. This is intentional indexer-budget protection, not double-counting.

**Backwards compatibility.** Download links minted by earlier versions — opaque
tokens resolved through a Redis lookup with a 14-day TTL — remain valid until
their original expiry. Legacy URL-shaped ids (`t=getnzb&id=INDEXER:https://…`,
issued before the opaque tokens) are honored **only** when the URL's scheme and
authority equal the owning indexer's configured `host` (a port equal to the
scheme's default is normalized away); any other id is refused with Newznab
error `300` (No such item), so a hydra API key cannot turn the pod into an SSRF
proxy. **Redis is not required for downloads** with the new tokens; it is still
used for the search cache and the daily limits.

**Known limits.** The token length grows with the guid, so a long URL-shaped
guid yields a long download URL. Token lifetime is bucket-bound (about 1–2 days)
rather than a configurable TTL.

**How the guid is chosen.** stateless-hydra takes the guid from the indexer's
RSS. When the RSS marks it `isPermaLink="true"`, the item's `<link>` is used as
the guid instead (a permalink guid *is* the link).

| Indexer / guid shape | `forceGetnzbRebuild` | `downloadFunction` | Upstream URL |
| --- | --- | --- | --- |
| altHUB-style: guid is the `.nzb` URL | `false` (default) | `getnzb` (default, unused) | the guid, fetched directly |
| drunkenSlug-style: `isPermaLink="true"`, `<link>` is the `.nzb` URL | `false` (default) | `getnzb` (default, unused) | the substituted `<link>`, fetched directly |
| details-page URL guid without a usable `.nzb` link | `true` | `get` (nZEDb classic) or `getnzb` | `t=<downloadFunction>&id=<guid>` |
| Non-URL (plain id) | ignored | `getnzb` default, or `get` | `t=<downloadFunction>&id=<guid>` |

Use `downloadFunction: get` for an nZEDb-style indexer that implements only the
classic `t=get` and exposes a plain (non-URL) guid:

```yaml
indexers:
  - name: nzedb_indexer
    host: "https://nzedb.example.net"
    apiKeyRef: "nzedb_indexer_key"
    downloadFunction: get      # rebuild non-URL guids with t=get
```

A details-page URL guid (fetching it returns HTML) needs
`forceGetnzbRebuild: true`; pick `downloadFunction` for the function the indexer
implements (`get` for nZEDb classic, `getnzb` otherwise).

Upstream Newznab error documents are detected and translated on the resolution
path, so a misconfigured option surfaces a clear Newznab error instead of
streaming HTML or an error body as a fake NZB.

## Caching

Search responses are cached in Redis keyed by the **normalized query** (the
request parameters with `apikey` removed, values trimmed and pairs sorted, so
parameter order does not matter). The key is a SHA-256 digest of that normalized
tuple serialized as JSON, so a parameter value can never imitate a tuple
boundary. The TTL is the indexer's `cacheTtlSeconds`
when set, otherwise the global `cache_ttl_seconds`; a non-positive TTL disables
caching. The cache shortens indexer API usage, which is why it is a core part
of the limits story. Clearing Redis is always safe: it only costs a cold cache
and a reset of the current day's counters.

Upstream responses are also bounded in memory. Each search/details/NZB fetch
streams at most `max_upstream_body_mib` (16 MiB by default, configurable) and
is abandoned with an indexer error if it grows larger; a search feed is
additionally refused when it exceeds **5 MiB** or contains more than **1000
items**. Oversized feeds are therefore rejected (the indexer is skipped, or a
Newznab error is returned on the download path) rather than buffered and parsed
whole, which protects the pod's memory limit.

## Monitoring

### Metrics

Prometheus metrics are exposed at `/metrics` under the `stateless_hydra_`
prefix. The endpoint is **unauthenticated** and served on the app port
(**5076**), so a plain Prometheus scrape only needs the Service/pod address:

```yaml
scrape_configs:
  - job_name: stateless-hydra
    metrics_path: /metrics
    static_configs:
      - targets: ["stateless-hydra.stateless-hydra.svc.cluster.local:5076"]
```

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `stateless_hydra_search_requests_total` | counter | `function` | Search requests handled, by Newznab function. |
| `stateless_hydra_search_duration_seconds` | histogram | `function` | End-to-end search latency. |
| `stateless_hydra_indexer_api_hits_total` | counter | `indexer` | Search requests sent to each indexer. |
| `stateless_hydra_indexer_nzb_pulls_total` | counter | `indexer` | NZB downloads served from each indexer. |
| `stateless_hydra_indexer_errors_total` | counter | `indexer` | Upstream errors per indexer. |
| `stateless_hydra_indexer_limit_reached_total` | counter | `indexer`, `kind` | Times a budget was hit (`kind` = `api` or `nzb`). |
| `stateless_hydra_cache_hits_total` | counter | `indexer` | Cache hits per indexer. |
| `stateless_hydra_cache_misses_total` | counter | `indexer` | Cache misses per indexer. |
| `stateless_hydra_limit_remaining` | gauge | `indexer`, `kind` | Remaining budget for the current window (`0` = unlimited; only present while limits are tracked). |

### Prometheus Operator (ServiceMonitor)

If you run the [Prometheus
Operator](https://github.com/prometheus-operator/prometheus-operator),
`k8s/servicemonitor.yaml` configures a 30s scrape of `/metrics`:

```sh
kubectl apply -f k8s/servicemonitor.yaml
# or as part of the Kustomize bundle:
kubectl apply -k k8s/
```

The ServiceMonitor selects the `stateless-hydra` Service by its
`app: stateless-hydra` label and scrapes the named `http` port (5076). It
requires the operator's `monitoring.coreos.com/v1` CRDs, and the Prometheus
instance that should scrape it must be allowed to discover this namespace — a
`serviceMonitorNamespaceSelector`/`namespaceSelector` that includes
`stateless-hydra` and a `serviceMonitorSelector` matching the manifest's
labels. If your Prometheus only selects labelled ServiceMonitors, add its
release label under `metadata.labels`. Clusters without the operator can simply
drop `servicemonitor.yaml` from `k8s/kustomization.yaml`.

### Grafana

An importable dashboard ships at `grafana/stateless-hydra-dashboard.json`
(schemaVersion 39, works with Grafana 9/10/11):

1. In Grafana, go to **Dashboards → New → Import**.
2. **Upload** `grafana/stateless-hydra-dashboard.json` (or paste its contents).
3. When prompted, pick your **Prometheus** data source for the `DS_PROMETHEUS`
   input and click **Import**.

The dashboard has three rows — **Overview** (search rate, cache hit ratio, 24h
API-hit/NZB-pull/error totals, searches by function and p50/p95 latency),
**Indexers** (per-indexer API hits, NZB pulls, errors, limit-reached and cache
hit/miss rates, plus tables of remaining API/NZB limits) and **Requests**
(request-duration overview and range-normalized searches per function). It
refreshes every 30s and defaults to a `now-6h` range.

## API usage examples

Replace `YOUR_HYDRA_API_KEY` with a value from `hydraApiKeys`. All endpoints
are under `/api`; authentication is via the `apikey` query parameter.

```sh
# Capability document (also useful to confirm auth and configuration)
curl -s "http://localhost:5076/api?t=caps&apikey=YOUR_HYDRA_API_KEY"

# General search
curl -s "http://localhost:5076/api?t=search&q=ubuntu&apikey=YOUR_HYDRA_API_KEY"

# TV search with season/episode
curl -s "http://localhost:5076/api?t=tvsearch&q=show+name&season=2&ep=5&apikey=YOUR_HYDRA_API_KEY"

# Movie search by IMDb/TMDb id
curl -s "http://localhost:5076/api?t=movie&imdbid=0111161&apikey=YOUR_HYDRA_API_KEY"

# Music and book searches
curl -s "http://localhost:5076/api?t=music&artist=artist&album=album&apikey=YOUR_HYDRA_API_KEY"
curl -s "http://localhost:5076/api?t=book&title=title&author=author&apikey=YOUR_HYDRA_API_KEY"

# Item details, then download the NZB (id is the guid from a result)
curl -s "http://localhost:5076/api?t=details&id=INDEXER:GUID&apikey=YOUR_HYDRA_API_KEY"
curl -s "http://localhost:5076/api?t=getnzb&id=INDEXER:GUID&apikey=YOUR_HYDRA_API_KEY" -o item.nzb
```

### Sonarr / Radarr / etc.

Add stateless-hydra as a **Newznab** indexer:

- **URL:** `http://<host>:5076/api`
- **API key:** one of the values in `hydraApiKeys`
- **Categories:** select what your indexers provide (Newznab standard ids).

## Error codes

Errors are returned as Newznab XML `<error code="..." description="..."/>`
with **HTTP 200** (the Newznab convention clients expect):

| Code | Meaning |
| --- | --- |
| `100` | Incorrect user credentials — missing/unknown `hydraApiKeys` entry. |
| `200` | Missing parameter. |
| `201` | Incorrect parameter. |
| `202` | No such function. |
| `203` | Function not available. |
| `300` | No such item (unknown guid / details not found). |
| `900` | Unknown error. |
| `910` | API hit limit reached. |
| `930` | Download limit reached. |

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```sh
uv sync            # create .venv and install dependencies
uv run pytest      # run the test suite (fakeredis + respx, no live services)
```

Quality gates before every commit (see `AGENTS.md` rule 8):

```sh
uv run ruff check . && uv run ruff format --check . && uv run pytest
```

Commits follow [Conventional Commits](https://www.conventionalcommits.org/)
(`type(scope): subject`, types `feat`, `fix`, `test`, `docs`, `chore`,
`refactor`, `build`, `ci`), one logical change per commit. Read `AGENTS.md`
for the full set of project rules.

## Release & CI

Versioning is driven by Conventional Commits through `python-semantic-release`
(configured in `pyproject.toml`): `feat` → minor, `fix` → patch, `BREAKING
CHANGE` → major, with tags of the form `v{version}`. Container images are
published to the GitHub Container Registry (ghcr.io) by the CI release
pipeline.
