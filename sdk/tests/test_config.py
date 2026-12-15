"""Config reads only the ANOTHERME_* application contract and never quotes a value."""

from __future__ import annotations

from pathlib import Path

import pytest

from anotherme_app_sdk import Config, ConfigError
from anotherme_app_sdk import config as config_module

APP_ID = "com.example.notes"
CORE_URL = "http://core:8000"
APP_TOKEN = "app-token-value"
PROXY_TOKEN = "proxy-token-value"
ROOT_PATH = "/apps/com.example.notes/"

REQUIRED = (
    "ANOTHERME_APP_ID",
    "ANOTHERME_CORE_URL",
    "ANOTHERME_APP_TOKEN",
    "ANOTHERME_PROXY_TOKEN",
    "ANOTHERME_ROOT_PATH",
)


def environment(**overrides: str | None) -> dict[str, str]:
    values: dict[str, str | None] = {
        "ANOTHERME_APP_ID": APP_ID,
        "ANOTHERME_CORE_URL": CORE_URL,
        "ANOTHERME_APP_TOKEN": APP_TOKEN,
        "ANOTHERME_PROXY_TOKEN": PROXY_TOKEN,
        "ANOTHERME_ROOT_PATH": ROOT_PATH,
        "ANOTHERME_DATA_DIR": "/data/app",
    }
    values.update(overrides)
    return {key: value for key, value in values.items() if value is not None}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    for name in (*REQUIRED, "ANOTHERME_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)

    def apply(values: dict[str, str]) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return apply


def test_from_env_reads_the_application_settings(env) -> None:
    env(environment())

    config = Config.from_env()

    assert config.app_id == APP_ID
    assert config.core_url == CORE_URL
    assert config.app_token == APP_TOKEN
    assert config.proxy_token == PROXY_TOKEN
    assert config.root_path == ROOT_PATH
    assert config.data_dir == Path("/data/app")


def test_data_dir_defaults_to_data(env) -> None:
    env(environment(ANOTHERME_DATA_DIR=None))

    assert Config.from_env().data_dir == Path("/data")


def test_core_url_trailing_slash_is_normalised(env) -> None:
    env(environment(ANOTHERME_CORE_URL="http://core:8000/"))

    assert Config.from_env().core_url == "http://core:8000"


@pytest.mark.parametrize("name", REQUIRED)
def test_missing_setting_names_only_the_variable(env, name: str) -> None:
    env(environment(**{name: None}))

    with pytest.raises(ConfigError) as info:
        Config.from_env()

    message = str(info.value)
    assert name in message
    for value in (APP_TOKEN, PROXY_TOKEN, APP_ID, CORE_URL, ROOT_PATH):
        assert value not in message


@pytest.mark.parametrize(
    "app_id",
    [
        "",
        "notes",
        "com.Example.notes",
        "com.example..notes",
        "com.example.notes/../other",
        "com.example.notes\n",
        "a" * 254,
    ],
)
def test_invalid_app_id_is_refused(env, app_id: str) -> None:
    env(environment(ANOTHERME_APP_ID=app_id))

    with pytest.raises(ConfigError) as info:
        Config.from_env()

    assert "ANOTHERME_APP_ID" in str(info.value)
    if app_id:
        assert app_id not in str(info.value)


@pytest.mark.parametrize(
    "core_url",
    [
        "",
        "core:8000",
        "ftp://core:8000",
        "http://user:secret@core:8000",
        "http://core:8000/?query=1",
        "http://core:8000/#fragment",
        "http:///missing-host",
        "http://core:not-a-port",
        "http://core:8000/\n",
    ],
)
def test_invalid_core_url_is_refused(env, core_url: str) -> None:
    env(environment(ANOTHERME_CORE_URL=core_url))

    with pytest.raises(ConfigError) as info:
        Config.from_env()

    assert "ANOTHERME_CORE_URL" in str(info.value)


@pytest.mark.parametrize(
    "token",
    ["", "has space", "line\nbreak", "tökén", "x" * 4097],
)
@pytest.mark.parametrize("name", ["ANOTHERME_APP_TOKEN", "ANOTHERME_PROXY_TOKEN"])
def test_invalid_token_is_refused_without_quoting_it(env, name: str, token: str) -> None:
    env(environment(**{name: token}))

    with pytest.raises(ConfigError) as info:
        Config.from_env()

    message = str(info.value)
    assert name in message
    if token:
        assert token not in message


@pytest.mark.parametrize(
    "root_path",
    [
        "",
        "apps/com.example.notes/",
        "/apps/com.example.notes",
        "/apps//com.example.notes/",
        "/apps/../com.example.notes/",
        "/apps/com.example.notes/?query=1",
        "/apps/com.example.notes/#fragment",
        "/apps/com.example.notes/\\",
        "/apps/com example/",
    ],
)
def test_invalid_root_path_is_refused(env, root_path: str) -> None:
    env(environment(ANOTHERME_ROOT_PATH=root_path))

    with pytest.raises(ConfigError) as info:
        Config.from_env()

    assert "ANOTHERME_ROOT_PATH" in str(info.value)


def test_root_path_slash_is_valid(env) -> None:
    env(environment(ANOTHERME_ROOT_PATH="/"))

    assert Config.from_env().root_path == "/"


@pytest.mark.parametrize("data_dir", ["", "data", "relative/path", "/data/evil\n"])
def test_invalid_data_dir_is_refused(env, data_dir: str) -> None:
    env(environment(ANOTHERME_DATA_DIR=data_dir))

    with pytest.raises(ConfigError) as info:
        Config.from_env()

    assert "ANOTHERME_DATA_DIR" in str(info.value)


def test_data_dir_with_a_nul_byte_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # Real process environments refuse NUL, so exercise the validation through a mapping.
    monkeypatch.setattr(
        config_module.os, "environ", environment(ANOTHERME_DATA_DIR="/data/\x00evil")
    )

    with pytest.raises(ConfigError) as info:
        Config.from_env()

    assert "ANOTHERME_DATA_DIR" in str(info.value)


def test_provider_keys_are_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = {*REQUIRED, "ANOTHERME_DATA_DIR"}

    class Guarded(dict):
        def get(self, key, default=None):
            assert key in allowed, f"Config read a non-application variable: {key}"
            return super().get(key, default)

        def __getitem__(self, key):
            assert key in allowed, f"Config read a non-application variable: {key}"
            return super().__getitem__(key)

    guarded = Guarded(environment())
    guarded["OPENAI_API_KEY"] = "sk-provider-secret"
    guarded["ANTHROPIC_API_KEY"] = "anthropic-provider-secret"
    monkeypatch.setattr(config_module.os, "environ", guarded)

    config = Config.from_env()

    assert config.app_token == APP_TOKEN
    assert "sk-provider-secret" not in repr(config)
    assert "anthropic-provider-secret" not in repr(config)
    assert not hasattr(config, "openai_api_key")


def test_token_values_are_not_in_repr(env) -> None:
    env(environment())

    assert APP_TOKEN not in repr(Config.from_env())
    assert PROXY_TOKEN not in repr(Config.from_env())
