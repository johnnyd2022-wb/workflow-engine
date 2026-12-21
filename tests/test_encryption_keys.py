"""Keys that seal Xero tokens and 2FA backup codes come from the environment or KeePassXC, never the source.

WB TEST-KEYS-KEEPASS (go-live assessment GOLIVE-2026-12-21, weakness 1): local and test used to seal
both with keys committed to this repository, while test holds a real Xero connection. Now every
environment refuses a missing, short or retired key; local and test read KeePassXC when the environment
has none; a previous key opens older values during a rotation; and `workflow rotate-encryption-keys`
re-seals stored values under the current key.
"""

from __future__ import annotations

import base64
import configparser
import hashlib
import secrets
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, select

from app.utils.config_loader import RETIRED_KEY_DIGESTS, Config, is_retired_key

# The keys that used to be committed. Public: here only to prove they are refused as current keys
# and still accepted as previous ones while stored values are re-sealed.
RETIRED_XERO_KEY = "dev-secret-key-change-in-production"
RETIRED_BACKUP_KEY = "workflow-engine-backup-codes-default-key-change-in-production"
KEYS = ("XERO_TOKEN_ENCRYPTION_KEY", "BACKUP_CODE_ENCRYPTION_KEY")
PROPERTY = {
    "XERO_TOKEN_ENCRYPTION_KEY": "xero_token_secret",
    "BACKUP_CODE_ENCRYPTION_KEY": "backup_code_encryption_key",
}


def _config(environment: str, ini: dict | None = None) -> Config:
    cfg = Config.__new__(Config)
    cfg.environment = environment
    cfg.config = configparser.ConfigParser()
    cfg.config.read_dict(ini or {})
    return cfg


@pytest.fixture
def keepass(monkeypatch):
    """Stand-in for KeePassXC: records which entries were asked for and answers from ``entries``."""
    asked: list[str] = []
    entries: dict[str, str] = {}

    def get_keepass_entry(entry_name=None, **_):
        asked.append(entry_name)
        return {"Password": entries[entry_name]} if entry_name in entries else {}

    import scripts.local_secrets

    monkeypatch.setattr(scripts.local_secrets, "get_keepass_entry", get_keepass_entry)
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"{name}_PREVIOUS", raising=False)
    return asked, entries


def test_the_retired_keys_are_no_longer_in_the_source():
    import app.core.security.backup_code_encryption as backup_module
    import app.utils.config_loader as config_module

    for module in (config_module, backup_module):
        source = open(module.__file__).read()
        assert RETIRED_XERO_KEY not in source and RETIRED_BACKUP_KEY not in source
    assert {
        hashlib.sha256(k.encode()).hexdigest() for k in (RETIRED_XERO_KEY, RETIRED_BACKUP_KEY)
    } == RETIRED_KEY_DIGESTS
    assert is_retired_key(RETIRED_XERO_KEY) and not is_retired_key(secrets.token_urlsafe(48))


@pytest.mark.parametrize("name", KEYS)
@pytest.mark.parametrize("environment", ["local", "test", "prod", "production"])
@pytest.mark.parametrize("value", [RETIRED_XERO_KEY, RETIRED_BACKUP_KEY, "too-short", "PROTECTED"])
def test_every_environment_refuses_a_retired_or_weak_key(name, environment, value, keepass, monkeypatch):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        getattr(_config(environment), PROPERTY[name])


@pytest.mark.parametrize("name", KEYS)
@pytest.mark.parametrize("environment", ["local", "test"])
def test_local_and_test_have_no_built_in_fallback(name, environment, keepass):
    asked, _ = keepass
    with pytest.raises(RuntimeError, match=name):
        getattr(_config(environment), PROPERTY[name])
    assert asked == [f"workflow-engine/{name}_{environment.upper()}"]


@pytest.mark.parametrize("name", KEYS)
def test_local_reads_the_test_entry_named_in_its_ini(name, keepass):
    """Local and test share one database, so local.ini names the _TEST entries."""
    asked, entries = keepass
    key = secrets.token_urlsafe(48)
    setting = "keepass_xero_token_key_entry" if name.startswith("XERO") else "keepass_backup_code_key_entry"
    entries[f"workflow-engine/{name}_TEST"] = key
    ini = configparser.ConfigParser()
    ini.read(Path(__file__).resolve().parents[1] / "app" / "config" / "local.ini")

    cfg = _config("local", {"app": {setting: ini.get("app", setting)}})

    assert getattr(cfg, PROPERTY[name]) == key
    assert getattr(cfg, PROPERTY[name]) == key
    assert asked == [f"workflow-engine/{name}_TEST"]  # read once per process


@pytest.mark.parametrize("name", KEYS)
def test_the_environment_wins_over_keepass(name, keepass, monkeypatch):
    asked, entries = keepass
    entries[f"workflow-engine/{name}_TEST"] = secrets.token_urlsafe(48)
    key = secrets.token_urlsafe(48)
    monkeypatch.setenv(name, key)

    assert getattr(_config("test"), PROPERTY[name]) == key
    assert asked == []


@pytest.mark.parametrize("name", KEYS)
def test_production_never_asks_keepass(name, keepass):
    asked, entries = keepass
    entries[f"workflow-engine/{name}_PROD"] = secrets.token_urlsafe(48)
    with pytest.raises(RuntimeError, match=name):
        getattr(_config("prod"), PROPERTY[name])
    assert asked == []


def _xero_fernet(secret: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def test_xero_tokens_sealed_under_a_previous_key_still_open_and_new_ones_use_the_current_key(keepass, monkeypatch):
    from app.features.crm.services import xero_oauth_service
    from app.features.crm.services.xero_oauth_service import XeroOAuthService

    current = secrets.token_urlsafe(48)
    monkeypatch.setenv("XERO_TOKEN_ENCRYPTION_KEY", current)
    monkeypatch.setattr(xero_oauth_service, "config", _config("test"))
    sealed_before = _xero_fernet(RETIRED_XERO_KEY).encrypt(b"stored-before").decode()

    with pytest.raises(InvalidToken):
        XeroOAuthService.decrypt(sealed_before)

    monkeypatch.setenv("XERO_TOKEN_ENCRYPTION_KEY_PREVIOUS", RETIRED_XERO_KEY)
    assert XeroOAuthService.decrypt(sealed_before) == "stored-before"
    sealed_now = XeroOAuthService.encrypt("stored-now")
    assert _xero_fernet(current).decrypt(sealed_now.encode()) == b"stored-now"
    with pytest.raises(InvalidToken):
        _xero_fernet(RETIRED_XERO_KEY).decrypt(sealed_now.encode())
    assert _xero_fernet(current).decrypt(XeroOAuthService.rotate(sealed_before).encode()) == b"stored-before"


def test_backup_codes_sealed_under_the_retired_default_open_with_it_as_previous_key(keepass, monkeypatch):
    from app.core.security.backup_code_encryption import BackupCodeEncryption
    from app.utils import config_loader

    current = Fernet.generate_key().decode()
    monkeypatch.setenv("BACKUP_CODE_ENCRYPTION_KEY", current)
    monkeypatch.setattr(config_loader, "config", _config("test"))
    sealed_before = BackupCodeEncryption.fernet_for(RETIRED_BACKUP_KEY).encrypt(b"ABCD-1234").decode()

    with pytest.raises(InvalidToken):
        BackupCodeEncryption().decrypt(sealed_before)

    monkeypatch.setenv("BACKUP_CODE_ENCRYPTION_KEY_PREVIOUS", RETIRED_BACKUP_KEY)
    assert BackupCodeEncryption().decrypt(sealed_before) == "ABCD-1234"
    rotated = BackupCodeEncryption().rotate(sealed_before)
    assert Fernet(current.encode()).decrypt(rotated.encode()) == b"ABCD-1234"


def test_app_refuses_to_start_without_a_backup_code_key(keepass, monkeypatch):
    from app.api.app_factory import create_app
    from app.utils.config_loader import config

    monkeypatch.setattr(config, "environment", "test")
    monkeypatch.setattr(config, "_keepass_secret_cache", {}, raising=False)
    monkeypatch.setenv("XERO_TOKEN_ENCRYPTION_KEY", secrets.token_urlsafe(48))
    with pytest.raises(RuntimeError, match="BACKUP_CODE_ENCRYPTION_KEY"):
        create_app()


def test_rotation_reseals_previous_key_values_in_every_org_and_leaves_the_rest(db, two_org_two_user, monkeypatch):
    from app.core.db.models.two_factor_backup_code import TwoFactorBackupCode
    from app.core.security.backup_code_encryption import BackupCodeEncryption
    from app.core.security.key_rotation import rotate_stored_secrets
    from app.core.security.tenant_scope import unscoped
    from app.core.utils.time import utc_now
    from app.features.crm.models.xero_oauth_token import XeroOAuthToken

    current_xero, current_backup = secrets.token_urlsafe(48), Fernet.generate_key().decode()
    monkeypatch.setenv("XERO_TOKEN_ENCRYPTION_KEY", current_xero)
    monkeypatch.setenv("BACKUP_CODE_ENCRYPTION_KEY", current_backup)
    monkeypatch.setenv("XERO_TOKEN_ENCRYPTION_KEY_PREVIOUS", RETIRED_XERO_KEY)
    monkeypatch.setenv("BACKUP_CODE_ENCRYPTION_KEY_PREVIOUS", RETIRED_BACKUP_KEY)
    old_xero, old_backup = _xero_fernet(RETIRED_XERO_KEY), BackupCodeEncryption.fernet_for(RETIRED_BACKUP_KEY)
    stranger = Fernet.generate_key().decode()  # a key nobody configured: a test run's throwaway key

    org_a, org_b = two_org_two_user["org_a"], two_org_two_user["org_b"]
    token = XeroOAuthToken(
        id=uuid4(), org_id=org_a.id, xero_tenant_id="rotation-test",
        access_token_encrypted=old_xero.encrypt(b"access").decode(),
        refresh_token_encrypted=_xero_fernet(current_xero).encrypt(b"refresh").decode(),
        expires_at=utc_now() + timedelta(minutes=30),
    )  # fmt: skip
    codes = [
        TwoFactorBackupCode(id=uuid4(), org_id=org_b.id, user_id=two_org_two_user["user_b"].id,
                            encrypted_code=fernet.encrypt(b"CODE-0001").decode())
        for fernet in (old_backup, Fernet(current_backup.encode()), Fernet(stranger.encode()))
    ]  # fmt: skip
    with unscoped():
        db.add_all([token, *codes])
        db.commit()
    stored = {code.id: code.encrypted_code for code in codes}
    ids = [code.id for code in codes]
    try:
        dry = rotate_stored_secrets(db, dry_run=True)
        assert dry["xero_oauth_tokens.access_token_encrypted"].rotated >= 1
        with unscoped():
            assert (
                db.execute(
                    select(XeroOAuthToken.access_token_encrypted).where(XeroOAuthToken.id == token.id)
                ).scalar_one()
                == token.access_token_encrypted
            )

        counts = rotate_stored_secrets(db)

        with unscoped():
            access, refresh = db.execute(
                select(XeroOAuthToken.access_token_encrypted, XeroOAuthToken.refresh_token_encrypted).where(
                    XeroOAuthToken.id == token.id
                )
            ).one()
            after = dict(
                db.execute(
                    select(TwoFactorBackupCode.id, TwoFactorBackupCode.encrypted_code).where(
                        TwoFactorBackupCode.id.in_(ids)
                    )
                ).all()
            )
        assert _xero_fernet(current_xero).decrypt(access.encode()) == b"access"  # re-sealed
        assert refresh == token.refresh_token_encrypted  # already current: untouched
        assert Fernet(current_backup.encode()).decrypt(after[ids[0]].encode()) == b"CODE-0001"  # re-sealed
        assert after[ids[1]] == stored[ids[1]] and after[ids[2]] == stored[ids[2]]  # current; unreadable
        assert counts["two_factor_backup_codes.encrypted_code"].unreadable >= 1
        rotate_stored_secrets(db)
        with unscoped():
            again = db.execute(
                select(XeroOAuthToken.access_token_encrypted).where(XeroOAuthToken.id == token.id)
            ).scalar_one()
        assert again == access  # a second run leaves a current value alone
    finally:
        with unscoped():
            db.execute(delete(TwoFactorBackupCode).where(TwoFactorBackupCode.id.in_(ids)))
            db.execute(delete(XeroOAuthToken).where(XeroOAuthToken.id == token.id))
            db.commit()
