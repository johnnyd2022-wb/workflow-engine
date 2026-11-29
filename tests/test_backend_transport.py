from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.cache.settings import describe, load
from app.utils.backend_transport import BackendTransport, postgres_options, postgres_url
from app.utils.config_loader import Config


@pytest.mark.parametrize("value", ["", "TCP", "mixed", " unix"])
def test_invalid_mode_fails_at_configuration_load(monkeypatch, value):
    monkeypatch.setenv("BE_BACKEND_TRANSPORT", value)
    with pytest.raises(ValueError, match="BE_BACKEND_TRANSPORT"):
        Config()


def test_tcp_is_default(monkeypatch):
    monkeypatch.delenv("BE_BACKEND_TRANSPORT", raising=False)
    assert BackendTransport.from_environment().mode == "tcp"


@pytest.mark.parametrize("transport", ["tcp", "unix"])
def test_both_urls_preserve_credentials_and_db(monkeypatch, transport):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("BE_BACKEND_TRANSPORT", transport)
    monkeypatch.setenv("BE_POSTGRES_HOST", "private-db")
    monkeypatch.setenv("BE_CACHE_HOST", "private-valkey")
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "1")
    monkeypatch.delenv("BIZE_CACHE_URL", raising=False)
    password = "' p@ss + / % ? # %2B '"
    monkeypatch.setenv("POSTGRES_PASSWORD", password)
    monkeypatch.setenv("BE_CACHE_PASSWORD", password)
    cfg = Config()
    cfg.config.set("cache", "db", "4")
    db = postgres_url(cfg)
    assert db.password == password
    assert db.database == cfg.db_name

    from redis.connection import parse_url

    settings = load(cfg)
    options = parse_url(settings.url)
    assert options["password"] == password
    assert options["db"] == 4
    assert password not in str(describe(settings))
    if transport == "unix":
        assert db.query["host"] == "/run/be-postgres"
        assert postgres_options(cfg)["hostaddr"] == ""
        assert options["path"] == "/run/be-cache/valkey.sock"
        assert parse_qs(urlsplit(settings.url).query)["db"] == ["4"]
    else:
        assert db.host == "private-db"
        assert options["host"] == "private-valkey"


def test_unix_rejects_tcp_override_and_tls_requirement(monkeypatch):
    monkeypatch.setenv("BE_BACKEND_TRANSPORT", "unix")
    monkeypatch.setenv("BIZE_CACHE_ENABLED", "1")
    monkeypatch.setenv("BIZE_CACHE_URL", "redis://localhost/0")
    cfg = Config()
    with pytest.raises(ValueError, match="conflicts"):
        load(cfg)
    cfg.config.set("database", "sslmode", "verify-full")
    with pytest.raises(ValueError, match="TLS"):
        postgres_options(cfg)


@pytest.mark.parametrize("name", ["BE_CACHE_SOCKET_PATH", "BE_POSTGRES_SOCKET_DIR"])
def test_unix_rejects_incomplete_socket_paths(monkeypatch, name):
    monkeypatch.setenv("BE_BACKEND_TRANSPORT", "unix")
    monkeypatch.setenv(name, "")
    with pytest.raises(ValueError, match=name):
        BackendTransport.from_environment()
