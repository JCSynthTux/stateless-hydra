"""Tests for the configuration layer.

All YAML fixtures are written inline into ``tmp_path`` so tests never depend on
files under ``config/`` (which a later task owns).
"""

import logging
from pathlib import Path

import pytest
import yaml
from fakeredis import aioredis

from stateless_hydra.config import (
    AppSettings,
    _ApiKeyRedactionFilter,
    load_api_keys,
    load_indexers,
    load_settings,
    resolve_indexer_key,
    resolve_nzb_token_signing_key,
    setup_logging,
)
from stateless_hydra.exceptions import ConfigError
from stateless_hydra.main import create_app

FULL_INDEXERS_YAML = """
indexers:
  - name: nzbgeek
    enabled: true
    host: https://api.nzbgeek.info
    apiPath: /api
    apiKeyRef: nzbgeek
    apiHitLimit: 1000
    nzbPullLimit: 500
    resetTime: "12:30"
    resetTimezone: Europe/Berlin
    timeoutSeconds: 15
    cacheTtlSeconds: 60
    searchTypes: [search, tvsearch]
    categories: [2000, 5000]
    proxyUrl: http://proxy.corp:3128
    forceGetnzbRebuild: true
    downloadFunction: get
"""

MINIMAL_INDEXERS_YAML = """
indexers:
  - name: minimalist
    host: https://api.example.invalid
    apiKeyRef: minimal
"""

DUPLICATE_INDEXERS_YAML = """
indexers:
  - name: nzbgeek
    host: https://api.nzbgeek.info
    apiKeyRef: nzbgeek
  - name: nzbgeek
    host: https://api.other.invalid
    apiKeyRef: other
"""

BAD_RESET_TIME_YAML = """
indexers:
  - name: bad
    host: https://api.example.invalid
    apiKeyRef: bad
    resetTime: "25:99"
"""

BAD_TIMEZONE_YAML = """
indexers:
  - name: bad
    host: https://api.example.invalid
    apiKeyRef: bad
    resetTimezone: Mars/Olympus
"""

UNKNOWN_TOP_LEVEL_KEYS_YAML = """
someUnknownKey: ignored
indexers:
  - name: anzb
    host: https://api.example.invalid
    apiKeyRef: anzb
"""

MISSING_INDEXERS_KEY_YAML = """
someUnknownKey: ignored
"""

NON_LIST_INDEXERS_YAML = """
indexers: not-a-list
"""

EMPTY_INDEXERS_YAML = """
indexers: []
"""

_FILE_SIGNING_KEY = "api-keys-file-signing-key-0123456789abcdef"

API_KEYS_YAML = f"""
apiKeys:
  nzbgeek: secret-key-123
  minimal: minimal-secret
hydraApiKeys:
  - client-key-1
  - client-key-2
nzbTokenSigningKey: "{_FILE_SIGNING_KEY}"
"""


def _write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_full_indexers_yaml_loads_all_fields(tmp_path):
    path = _write(tmp_path, "indexers.yaml", FULL_INDEXERS_YAML)
    indexers = load_indexers(path)

    assert len(indexers) == 1
    indexer = indexers[0]
    assert indexer.name == "nzbgeek"
    assert indexer.enabled is True
    assert indexer.host == "https://api.nzbgeek.info"
    assert indexer.api_path == "/api"
    assert indexer.api_key_ref == "nzbgeek"
    assert indexer.api_hit_limit == 1000
    assert indexer.nzb_pull_limit == 500
    assert indexer.reset_time == "12:30"
    assert indexer.reset_timezone == "Europe/Berlin"
    assert indexer.timeout_seconds == 15
    assert indexer.cache_ttl_seconds == 60
    assert indexer.search_types == ["search", "tvsearch"]
    assert indexer.categories == [2000, 5000]
    assert indexer.proxy_url == "http://proxy.corp:3128"
    assert indexer.force_getnzb_rebuild is True
    assert indexer.download_function == "get"


def test_force_getnzb_rebuild_defaults_false(tmp_path):
    path = _write(tmp_path, "indexers.yaml", MINIMAL_INDEXERS_YAML)
    indexer = load_indexers(path)[0]

    assert indexer.force_getnzb_rebuild is False


def test_force_getnzb_rebuild_alias_parses(tmp_path):
    path = _write(
        tmp_path,
        "indexers.yaml",
        "indexers:\n  - name: flagged\n    host: https://api.example.invalid\n"
        "    apiKeyRef: flagged\n    forceGetnzbRebuild: true\n",
    )
    indexer = load_indexers(path)[0]

    assert indexer.force_getnzb_rebuild is True


def test_download_function_defaults_to_getnzb(tmp_path):
    path = _write(tmp_path, "indexers.yaml", MINIMAL_INDEXERS_YAML)
    indexer = load_indexers(path)[0]

    assert indexer.download_function == "getnzb"


def test_download_function_alias_parses_get(tmp_path):
    path = _write(
        tmp_path,
        "indexers.yaml",
        "indexers:\n  - name: getter\n    host: https://api.example.invalid\n"
        "    apiKeyRef: getter\n    downloadFunction: get\n",
    )
    indexer = load_indexers(path)[0]

    assert indexer.download_function == "get"


def test_invalid_download_function_raises_config_error(tmp_path):
    path = _write(
        tmp_path,
        "indexers.yaml",
        "indexers:\n  - name: bad\n    host: https://api.example.invalid\n"
        "    apiKeyRef: bad\n    downloadFunction: download\n",
    )
    with pytest.raises(ConfigError):
        load_indexers(path)


def test_indexer_defaults_applied(tmp_path):
    path = _write(tmp_path, "indexers.yaml", MINIMAL_INDEXERS_YAML)
    indexer = load_indexers(path)[0]

    assert indexer.enabled is True
    assert indexer.api_path == "/api"
    assert indexer.api_hit_limit == 0
    assert indexer.nzb_pull_limit == 0
    assert indexer.reset_time == "00:00"
    assert indexer.reset_timezone == "UTC"
    assert indexer.timeout_seconds == 30.0
    assert indexer.cache_ttl_seconds is None
    assert indexer.search_types == ["search", "tvsearch", "movie", "music", "book"]
    assert indexer.categories is None
    assert indexer.proxy_url is None
    assert indexer.force_getnzb_rebuild is False


def test_explicit_search_types_overrides_default(tmp_path):
    path = _write(
        tmp_path,
        "indexers.yaml",
        "indexers:\n  - name: restricted\n    host: https://api.example.invalid\n"
        "    apiKeyRef: restricted\n    searchTypes: [search]\n",
    )
    indexer = load_indexers(path)[0]

    assert indexer.search_types == ["search"]


def test_unknown_top_level_keys_are_ignored(tmp_path):
    path = _write(tmp_path, "indexers.yaml", UNKNOWN_TOP_LEVEL_KEYS_YAML)
    indexers = load_indexers(path)
    assert [indexer.name for indexer in indexers] == ["anzb"]


def test_missing_indexers_key_raises_config_error(tmp_path):
    path = _write(tmp_path, "indexers.yaml", MISSING_INDEXERS_KEY_YAML)
    with pytest.raises(ConfigError):
        load_indexers(path)


def test_non_list_indexers_raises_config_error(tmp_path):
    path = _write(tmp_path, "indexers.yaml", NON_LIST_INDEXERS_YAML)
    with pytest.raises(ConfigError):
        load_indexers(path)


def test_empty_indexers_list_loads_to_empty(tmp_path):
    path = _write(tmp_path, "indexers.yaml", EMPTY_INDEXERS_YAML)
    assert load_indexers(path) == []


def test_invalid_reset_time_raises_config_error(tmp_path):
    path = _write(tmp_path, "indexers.yaml", BAD_RESET_TIME_YAML)
    with pytest.raises(ConfigError):
        load_indexers(path)


@pytest.mark.parametrize("value", ["1:30", " 12:30 ", "24:00", "+1:30", "12:60"])
def test_reset_time_strict_format_rejects_invalid(tmp_path, value):
    path = _write(
        tmp_path,
        "indexers.yaml",
        f"indexers:\n  - name: bad\n    host: https://api.example.invalid\n"
        f'    apiKeyRef: bad\n    resetTime: "{value}"\n',
    )
    with pytest.raises(ConfigError):
        load_indexers(path)


def test_invalid_reset_timezone_raises_config_error(tmp_path):
    path = _write(tmp_path, "indexers.yaml", BAD_TIMEZONE_YAML)
    with pytest.raises(ConfigError):
        load_indexers(path)


def test_duplicate_indexer_names_raise_config_error(tmp_path):
    path = _write(tmp_path, "indexers.yaml", DUPLICATE_INDEXERS_YAML)
    with pytest.raises(ConfigError):
        load_indexers(path)


def test_missing_indexers_file_raises_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_indexers(str(tmp_path / "does-not-exist.yaml"))


def test_resolve_indexer_key_missing_ref_raises_config_error(tmp_path):
    indexers_path = _write(tmp_path, "indexers.yaml", MINIMAL_INDEXERS_YAML)
    api_keys_path = _write(tmp_path, "api-keys.yaml", "apiKeys: {}\n")

    indexer = load_indexers(indexers_path)[0]
    api_keys = load_api_keys(api_keys_path)

    with pytest.raises(ConfigError):
        resolve_indexer_key(indexer, api_keys)


def test_resolve_indexer_key_returns_secret(tmp_path):
    indexers_path = _write(tmp_path, "indexers.yaml", MINIMAL_INDEXERS_YAML)
    api_keys_path = _write(tmp_path, "api-keys.yaml", API_KEYS_YAML)

    indexer = load_indexers(indexers_path)[0]
    api_keys = load_api_keys(api_keys_path)

    assert resolve_indexer_key(indexer, api_keys) == "minimal-secret"


def test_api_keys_file_with_hydra_keys_loads(tmp_path):
    path = _write(tmp_path, "api-keys.yaml", API_KEYS_YAML)
    api_keys = load_api_keys(path)

    assert api_keys.api_keys == {"nzbgeek": "secret-key-123", "minimal": "minimal-secret"}
    assert api_keys.hydra_api_keys == ["client-key-1", "client-key-2"]
    assert api_keys.nzb_token_signing_key == _FILE_SIGNING_KEY


def test_missing_api_keys_file_raises_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_api_keys(str(tmp_path / "missing-api-keys.yaml"))


# --- placeholder denylist (audit 4.2) ---------------------------------------
#
# The shipped secret templates are public, so an unreplaced CHANGE_ME value
# would be a publicly known client API key (the only auth factor on /api).


@pytest.mark.parametrize(
    "value",
    ["CHANGE_ME", "CHANGE_ME_BEFORE_DEPLOY", "change_me", "Change_Me_1"],
)
def test_placeholder_hydra_api_key_is_rejected(tmp_path, value):
    path = _write(tmp_path, "api-keys.yaml", f'hydraApiKeys:\n  - "{value}"\n')

    with pytest.raises(ConfigError, match="hydraApiKeys"):
        load_api_keys(path)


def test_placeholder_api_key_value_is_rejected(tmp_path):
    path = _write(
        tmp_path,
        "api-keys.yaml",
        'apiKeys:\n  upstream: "CHANGE_ME_XYZ"\nhydraApiKeys:\n  - client-key-1\n',
    )

    with pytest.raises(ConfigError, match="apiKeys values for refs") as excinfo:
        load_api_keys(path)
    # The offending ref is named, the placeholder value itself need not be.
    assert "upstream" in str(excinfo.value)


def test_non_placeholder_short_and_real_looking_keys_load(tmp_path):
    # The denylist must stay narrow: "test"-style and short operator keys are
    # legitimate, only obvious shipped placeholders are refused.
    path = _write(
        tmp_path,
        "api-keys.yaml",
        'apiKeys:\n  upstream: "real-key-abc"\nhydraApiKeys:\n  - test\n',
    )

    api_keys = load_api_keys(path)

    assert api_keys.api_keys == {"upstream": "real-key-abc"}
    assert api_keys.hydra_api_keys == ["test"]


_K8S_SECRET_TEMPLATE = Path(__file__).resolve().parents[1] / "k8s" / "secret-api-keys.yaml"
_COMPOSE_API_KEYS_TEMPLATE = Path(__file__).resolve().parents[1] / "config" / "api-keys.yaml"


def _k8s_template_api_keys_yaml() -> str:
    """The api-keys.yaml embedded in the shipped Kubernetes Secret template."""
    manifest = yaml.safe_load(_K8S_SECRET_TEMPLATE.read_text(encoding="utf-8"))
    return manifest["stringData"]["api-keys.yaml"]


@pytest.mark.parametrize("path", [_K8S_SECRET_TEMPLATE, _COMPOSE_API_KEYS_TEMPLATE])
def test_shipped_templates_fail_closed_on_placeholders(tmp_path, path):
    # Audit 4.2: booting either shipped template must be impossible until every
    # placeholder is replaced, because the values are public.
    text = _k8s_template_api_keys_yaml() if path == _K8S_SECRET_TEMPLATE else path.read_text()
    data = yaml.safe_load(text)

    assert data["hydraApiKeys"] == []
    with pytest.raises(ConfigError, match="apiKeys values for refs"):
        load_api_keys(_write(tmp_path, "api-keys.yaml", text))


def test_k8s_secret_template_boots_only_after_all_placeholders_replaced(tmp_path):
    # Replay the operator's edits in order and prove each remaining placeholder
    # still blocks startup (signing key and hydraApiKeys are checked by
    # create_app after the api-keys file validates).
    template = _k8s_template_api_keys_yaml()
    api_keys_path = tmp_path / "api-keys.yaml"
    (tmp_path / "indexers.yaml").write_text("indexers: []\n", encoding="utf-8")

    def settings(**overrides) -> AppSettings:
        values = {
            "indexers_file": str(tmp_path / "indexers.yaml"),
            "api_keys_file": str(api_keys_path),
            "log_level": "CRITICAL",
            **overrides,
        }
        return AppSettings(**values)

    # As shipped: the apiKeys placeholders are refused before anything boots.
    api_keys_path.write_text(template, encoding="utf-8")
    with pytest.raises(ConfigError, match="apiKeys values for refs"):
        create_app(
            settings(nzb_token_signing_key=_TEST_SIGNING_KEY),
            redis_client=aioredis.FakeRedis(),
        )

    # Stage 1: real indexer keys, hydraApiKeys still empty -> still refused.
    data = yaml.safe_load(template)
    data["apiKeys"] = {"example_indexer_key": "real-indexer-key-1"}
    api_keys_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigError, match="hydraApiKeys"):
        create_app(
            settings(nzb_token_signing_key=_TEST_SIGNING_KEY),
            redis_client=aioredis.FakeRedis(),
        )

    # Stage 2: hydra key added, the shipped short signing key remains -> refused.
    data["hydraApiKeys"] = ["real-client-key-1"]
    api_keys_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigError, match="signing key"):
        create_app(settings(), redis_client=aioredis.FakeRedis())

    # Stage 3: every placeholder replaced -> boots.
    data["nzbTokenSigningKey"] = _TEST_SIGNING_KEY
    api_keys_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    app = create_app(settings(), redis_client=aioredis.FakeRedis())

    assert app.state.hydra_api_keys == ["real-client-key-1"]


# --- NZB signing key resolution ---------------------------------------------


def test_resolve_uses_api_keys_file_key_when_settings_empty(tmp_path):
    api_keys = load_api_keys(_write(tmp_path, "api-keys.yaml", API_KEYS_YAML))

    resolved = resolve_nzb_token_signing_key("", api_keys.nzb_token_signing_key)

    assert resolved == _FILE_SIGNING_KEY


def test_resolve_prefers_settings_key_over_api_keys_file(tmp_path):
    api_keys = load_api_keys(_write(tmp_path, "api-keys.yaml", API_KEYS_YAML))
    settings_key = "settings-override-signing-key-0123456789"

    resolved = resolve_nzb_token_signing_key(settings_key, api_keys.nzb_token_signing_key)

    assert resolved == settings_key


def test_resolve_strips_both_sources(tmp_path):
    api_keys = load_api_keys(_write(tmp_path, "api-keys.yaml", API_KEYS_YAML))

    resolved = resolve_nzb_token_signing_key("   ", f"  {api_keys.nzb_token_signing_key}  ")

    assert resolved == _FILE_SIGNING_KEY


def test_resolve_missing_in_both_sources_raises_config_error():
    with pytest.raises(ConfigError):
        resolve_nzb_token_signing_key("", None)


def test_resolve_short_api_keys_file_key_raises_config_error():
    with pytest.raises(ConfigError):
        resolve_nzb_token_signing_key("", "too-short")


_TEST_SIGNING_KEY = "unit-test-signing-key-0123456789abcdef"


def _clear_sh_env(monkeypatch):
    for field_name in AppSettings.model_fields:
        monkeypatch.delenv(f"SH_{field_name.upper()}", raising=False)
    # ``nzb_token_signing_key`` may come from the api-keys file; give tests a
    # valid settings-level value so only the setting under test controls the
    # outcome.
    monkeypatch.setenv("SH_NZB_TOKEN_SIGNING_KEY", _TEST_SIGNING_KEY)


def test_settings_defaults_when_nothing_set(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    settings = load_settings(str(tmp_path / "missing-app.yaml"))

    assert settings.log_level == "INFO"
    assert settings.user_agent == "stateless-hydra/0.1.0"
    assert settings.redis_url == "redis://localhost:6379/0"
    assert settings.cache_ttl_seconds == 900
    assert settings.dedupe_by_title is False
    assert settings.max_results_per_indexer == 100
    assert settings.max_upstream_body_mib == 16
    assert settings.global_proxy_url is None
    assert settings.host == "0.0.0.0"
    assert settings.port == 5076
    assert settings.public_base_url is None
    assert settings.nzb_token_signing_key == _TEST_SIGNING_KEY


def test_max_upstream_body_mib_defaults_to_16_mib(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)

    settings = load_settings(str(tmp_path / "missing-app.yaml"))

    assert settings.max_upstream_body_mib == 16


@pytest.mark.parametrize("value", ["0", "-1"])
def test_max_results_per_indexer_must_be_positive(tmp_path, monkeypatch, value):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", f"max_results_per_indexer: {value}\n")

    with pytest.raises(ConfigError, match="max_results_per_indexer must be at least 1"):
        load_settings(path)


def test_max_results_per_indexer_rejects_values_over_feed_cap(tmp_path, monkeypatch):
    # The feed parser refuses >1000-item responses, so a larger request would
    # make every compliant indexer's page get discarded wholesale.
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", "max_results_per_indexer: 1001\n")

    with pytest.raises(ConfigError, match="1000-item feed cap"):
        load_settings(path)


@pytest.mark.parametrize("value", [1, 1000])
def test_max_results_per_indexer_accepts_bounds(tmp_path, monkeypatch, value):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", f"max_results_per_indexer: {value}\n")

    assert load_settings(path).max_results_per_indexer == value


@pytest.mark.parametrize("value", ["0", "-1", "-16"])
def test_max_upstream_body_mib_must_be_positive(tmp_path, monkeypatch, value):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", f"max_upstream_body_mib: {value}\n")

    with pytest.raises(ConfigError, match="max_upstream_body_mib"):
        load_settings(path)


@pytest.mark.parametrize("value", [1, 8, 512])
def test_max_upstream_body_mib_loads_from_yaml(tmp_path, monkeypatch, value):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", f"max_upstream_body_mib: {value}\n")

    assert load_settings(path).max_upstream_body_mib == value


def test_max_upstream_body_mib_env_override_wins(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", "max_upstream_body_mib: 8\n")
    monkeypatch.setenv("SH_MAX_UPSTREAM_BODY_MIB", "2")

    assert load_settings(path).max_upstream_body_mib == 2


def test_public_base_url_defaults_to_none(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)

    assert load_settings(str(tmp_path / "missing-app.yaml")).public_base_url is None


def test_public_base_url_strips_trailing_slash(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", "public_base_url: https://hydra.example.com/\n")

    assert load_settings(path).public_base_url == "https://hydra.example.com"


def test_public_base_url_empty_means_unset(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", 'public_base_url: ""\n')

    assert load_settings(path).public_base_url is None


def test_public_base_url_keeps_path_without_adding_or_removing_a_slash(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", "public_base_url: https://hydra.example.com/api\n")

    assert load_settings(path).public_base_url == "https://hydra.example.com/api"


def test_public_base_url_env_override_wins(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", "public_base_url: https://yaml.example.com\n")
    monkeypatch.setenv("SH_PUBLIC_BASE_URL", "https://env.example.com/base")

    assert load_settings(path).public_base_url == "https://env.example.com/base"


def test_public_base_url_rejects_netloc_without_a_hostname():
    # ``https://:8080`` has a non-empty netloc but no host at all; the netloc
    # check alone would accept it and every advertised link would be broken.
    with pytest.raises(ValueError, match="public_base_url"):
        AppSettings(public_base_url="https://:8080")


@pytest.mark.parametrize(
    "value",
    [
        "hydra.example.com",  # no scheme
        "ftp://hydra.example.com",  # wrong scheme
        "https://",  # no host
        "https://:8080",  # port but no host
        "https://hydra.example.com trailing",  # trailing junk
        "https://hydra.example.com/ ",  # trailing whitespace
        "https://h/base?x=1",  # query string
        "https://h#f",  # fragment
        "https://user:pass@h",  # userinfo
        "https://h:badport/",  # non-numeric port
    ],
)
def test_public_base_url_rejects_invalid_values(tmp_path, monkeypatch, value):
    _clear_sh_env(monkeypatch)
    path = _write(tmp_path, "app.yaml", f"public_base_url: {value!r}\n")

    with pytest.raises(ConfigError, match="public_base_url"):
        load_settings(path)


def test_missing_nzb_token_signing_key_loads_then_resolve_raises(tmp_path, monkeypatch):
    # load_settings no longer fails when no signing key is set: the final check
    # is deferred to resolve_nzb_token_signing_key (called from create_app)
    # because the api-keys.yaml file, the primary source, is read there.
    for field_name in AppSettings.model_fields:
        monkeypatch.delenv(f"SH_{field_name.upper()}", raising=False)

    settings = load_settings(str(tmp_path / "missing-app.yaml"))

    assert settings.nzb_token_signing_key == ""
    with pytest.raises(ConfigError):
        resolve_nzb_token_signing_key(settings.nzb_token_signing_key, None)


def test_empty_nzb_token_signing_key_loads_then_resolve_raises(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    monkeypatch.setenv("SH_NZB_TOKEN_SIGNING_KEY", "   ")

    settings = load_settings(str(tmp_path / "missing-app.yaml"))

    # An all-whitespace value strips to empty and is not itself a short key.
    assert settings.nzb_token_signing_key == ""
    with pytest.raises(ConfigError):
        resolve_nzb_token_signing_key(settings.nzb_token_signing_key, None)


def test_create_app_without_any_signing_key_raises_config_error(tmp_path, monkeypatch):
    # Startup with neither a settings override nor a nzbTokenSigningKey field in
    # the api-keys file must fail fast with a clear ConfigError.
    for field_name in AppSettings.model_fields:
        monkeypatch.delenv(f"SH_{field_name.upper()}", raising=False)
    (tmp_path / "indexers.yaml").write_text(
        "indexers:\n  - name: ix\n    host: https://ix.example.com\n    apiKeyRef: anything\n",
        encoding="utf-8",
    )
    (tmp_path / "api-keys.yaml").write_text(
        "apiKeys:\n  anything: value\nhydraApiKeys:\n  - test-key\n",
        encoding="utf-8",
    )
    settings = AppSettings(
        indexers_file=str(tmp_path / "indexers.yaml"),
        api_keys_file=str(tmp_path / "api-keys.yaml"),
        log_level="CRITICAL",
    )

    with pytest.raises(ConfigError):
        create_app(settings, redis_client=aioredis.FakeRedis())


def test_short_nzb_token_signing_key_raises_config_error(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    monkeypatch.setenv("SH_NZB_TOKEN_SIGNING_KEY", "too-short")

    with pytest.raises(ConfigError):
        load_settings(str(tmp_path / "missing-app.yaml"))


def test_nzb_token_signing_key_from_yaml_only(tmp_path, monkeypatch):
    # A key supplied only in app.yaml (no SH_* env var) must be accepted: the
    # required-value check runs on the merged config, not before the YAML read.
    _clear_sh_env(monkeypatch)
    monkeypatch.delenv("SH_NZB_TOKEN_SIGNING_KEY", raising=False)
    path = _write(
        tmp_path,
        "app.yaml",
        "nzb_token_signing_key: yaml-only-signing-key-0123456789abc\n",
    )

    settings = load_settings(path)

    assert settings.nzb_token_signing_key == "yaml-only-signing-key-0123456789abc"


def test_sh_app_config_env_selects_yaml_path(tmp_path, monkeypatch):
    # F1 regression: the app YAML path must come from SH_APP_CONFIG when set
    # (the path was briefly hardcoded to the default and the env var ignored).
    _clear_sh_env(monkeypatch)
    # Drop the helper's env key so the key inside the selected YAML is used,
    # proving the file at SH_APP_CONFIG -- not the default path -- was read.
    monkeypatch.delenv("SH_NZB_TOKEN_SIGNING_KEY", raising=False)
    path = _write(
        tmp_path,
        "app.yaml",
        "port: 6100\nnzb_token_signing_key: env-selected-signing-key-0123456789\n",
    )
    monkeypatch.setenv("SH_APP_CONFIG", path)

    settings = load_settings()

    assert settings.port == 6100
    assert settings.nzb_token_signing_key == "env-selected-signing-key-0123456789"


def test_nzb_token_signing_key_is_stripped(tmp_path, monkeypatch):
    # F3: the model stores the stripped key so the length check and the HMAC
    # key material agree.
    _clear_sh_env(monkeypatch)
    monkeypatch.setenv("SH_NZB_TOKEN_SIGNING_KEY", f"  {_TEST_SIGNING_KEY}  ")

    settings = load_settings(str(tmp_path / "missing-app.yaml"))

    assert settings.nzb_token_signing_key == _TEST_SIGNING_KEY


def test_settings_yaml_values_load(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    path = _write(
        tmp_path,
        "app.yaml",
        "log_level: DEBUG\nport: 6000\nredis_url: redis://redis:6379/2\n",
    )
    settings = load_settings(path)

    assert settings.log_level == "DEBUG"
    assert settings.port == 6000
    assert settings.redis_url == "redis://redis:6379/2"


def test_env_overrides_yaml(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    path = _write(
        tmp_path,
        "app.yaml",
        "port: 6000\nlog_level: DEBUG\nmax_results_per_indexer: 50\n",
    )
    monkeypatch.setenv("SH_PORT", "9999")
    monkeypatch.setenv("SH_LOG_LEVEL", "WARNING")

    settings = load_settings(path)

    assert settings.port == 9999
    assert settings.log_level == "WARNING"
    assert settings.max_results_per_indexer == 50


def test_invalid_env_value_raises_config_error(tmp_path, monkeypatch):
    _clear_sh_env(monkeypatch)
    monkeypatch.setenv("SH_PORT", "notanint")

    with pytest.raises(ConfigError):
        load_settings(str(tmp_path / "missing-app.yaml"))


def _access_record(path: str) -> logging.LogRecord:
    """A LogRecord shaped like uvicorn's access log (args tuple form)."""
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:1234", "GET", path, "1.1", 200),
        exc_info=None,
    )


def test_access_log_filter_redacts_apikey_from_path():
    record = _access_record("/api?t=search&q=ubuntu&apikey=supersecret&limit=5")

    assert _ApiKeyRedactionFilter().filter(record) is True

    rendered = record.getMessage()
    assert "supersecret" not in rendered
    assert "apikey=REDACTED" in rendered
    # Non-secret parameters must survive untouched.
    assert "q=ubuntu" in rendered
    assert "limit=5" in rendered


def test_access_log_filter_redacts_plain_message_without_args():
    filter_ = _ApiKeyRedactionFilter()
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="proxying /api?t=search&apikey=leaked",
        args=None,
        exc_info=None,
    )

    filter_.filter(record)

    assert "leaked" not in record.getMessage()
    assert "apikey=REDACTED" in record.getMessage()


def test_setup_logging_installs_access_log_filter_once():
    logger = logging.getLogger("uvicorn.access")

    setup_logging(
        AppSettings(log_level="CRITICAL", nzb_token_signing_key=_TEST_SIGNING_KEY), force=False
    )
    setup_logging(
        AppSettings(log_level="CRITICAL", nzb_token_signing_key=_TEST_SIGNING_KEY), force=False
    )

    filters = [f for f in logger.filters if isinstance(f, _ApiKeyRedactionFilter)]
    assert len(filters) == 1


def test_redaction_filter_redacts_args_from_non_access_logger():
    record = logging.LogRecord(
        name="stateless_hydra.api.routes",
        level=logging.DEBUG,
        pathname=__file__,
        lineno=1,
        msg="proxying %s",
        args=("https://upstream.invalid/api?q=x&apikey=msgsecret",),
        exc_info=None,
    )

    assert _ApiKeyRedactionFilter().filter(record) is True

    rendered = record.getMessage()
    assert "msgsecret" not in rendered
    assert "apikey=REDACTED" in rendered
    assert "https://upstream.invalid/api?q=x" in rendered


def test_redaction_filter_redacts_plain_message_from_non_access_logger():
    record = logging.LogRecord(
        name="stateless_hydra.api.routes",
        level=logging.DEBUG,
        pathname=__file__,
        lineno=1,
        msg="proxying https://upstream.invalid/api?apikey=msgsecret",
        args=None,
        exc_info=None,
    )

    _ApiKeyRedactionFilter().filter(record)

    assert "msgsecret" not in record.getMessage()
    assert "apikey=REDACTED" in record.getMessage()


def test_setup_logging_installs_redaction_filter_on_root_handlers_once():
    for _ in range(2):
        setup_logging(
            AppSettings(log_level="CRITICAL", nzb_token_signing_key=_TEST_SIGNING_KEY),
            force=False,
        )

    root = logging.getLogger()
    root_filters = [f for f in root.filters if isinstance(f, _ApiKeyRedactionFilter)]
    assert len(root_filters) == 1
    assert root.handlers
    for handler in root.handlers:
        handler_filters = [f for f in handler.filters if isinstance(f, _ApiKeyRedactionFilter)]
        assert len(handler_filters) == 1


class _CapturingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_root_style_handler_redacts_stateless_hydra_record():
    logger = logging.getLogger("stateless_hydra")
    handler = _CapturingHandler()
    handler.addFilter(_ApiKeyRedactionFilter())
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        logger.warning("leak %s", "https://upstream.invalid/api?apikey=rawsecret")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    assert handler.messages
    assert "rawsecret" not in handler.messages[0]
    assert "apikey=REDACTED" in handler.messages[0]
