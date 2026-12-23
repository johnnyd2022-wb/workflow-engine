"""The test environment's data-encryption keys: KeePassXC entries and the matching CI/CD variables.

    python3 scripts/test_secrets.py check            # which KeePassXC entries exist
    python3 scripts/test_secrets.py init             # create the missing ones (random Fernet keys)
    python3 scripts/test_secrets.py push-ci          # copy them to GitLab as protected, masked CI/CD variables
    python3 scripts/test_secrets.py push-previous    # set the *_PREVIOUS_TEST variables to the retired keys
    python3 scripts/test_secrets.py drop-previous    # remove them once `workflow rotate-encryption-keys` is done

The keys seal Xero OAuth tokens and 2FA backup codes in the workflow-engine-test database. Local
development shares that database, so local.ini and test.ini both name these entries, and the CD deploy
reads the same values from XERO_TOKEN_ENCRYPTION_KEY_TEST / BACKUP_CODE_ENCRYPTION_KEY_TEST.

`push-previous` takes the retired development keys from git history (RETIRED_FROM, the last revision
that committed them) and checks each against RETIRED_KEY_DIGESTS before using it. Nothing here prints
a key: values travel on stdin.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import local_secrets  # noqa: E402
import prod_secrets  # noqa: E402

# Read from the source rather than imported: importing the config module would load the whole configuration.
_CONFIG_SOURCE = (ROOT / "app/utils/config_loader.py").read_text()
RETIRED_KEY_DIGESTS = frozenset(
    re.findall(r'"([0-9a-f]{64})"', _CONFIG_SOURCE[_CONFIG_SOURCE.index("RETIRED_KEY_DIGESTS") :][:400])
)

GROUP = prod_secrets.GROUP
SECRETS = (
    prod_secrets.Secret(
        f"{GROUP}/XERO_TOKEN_ENCRYPTION_KEY_TEST",
        "XERO_TOKEN_ENCRYPTION_KEY",
        prod_secrets._fernet_key,
        "Seals Xero tokens on test and local. Change it only through `workflow rotate-encryption-keys`.",
    ),
    prod_secrets.Secret(
        f"{GROUP}/BACKUP_CODE_ENCRYPTION_KEY_TEST",
        "BACKUP_CODE_ENCRYPTION_KEY",
        prod_secrets._fernet_key,
        "Seals 2FA backup codes on test and local. Change it only through `workflow rotate-encryption-keys`.",
    ),
)
# Used only by a deploy from this host (scripts/run_admin.sh), so `push-ci` leaves it out.
HOST_SECRETS = (
    prod_secrets.Secret(
        f"{GROUP}/ADMIN_DB_PASSWORD_TEST",
        "ADMIN_DB_PASSWORD",
        prod_secrets._random_token,
        "Password of workflow_admin, the test admin site's own database login. scripts/run_admin.sh sets it "
        "in the database on every deploy.",
        username="workflow_admin",
    ),
)
# The last revision with the development keys committed, and where each lived.
RETIRED_FROM = "59fd1fa1"
RETIRED_SOURCES = {
    "XERO_TOKEN_ENCRYPTION_KEY": ("app/utils/config_loader.py", r'^DEV_SECRET_KEY = "([^"]+)"'),
    "BACKUP_CODE_ENCRYPTION_KEY": (
        "app/core/security/backup_code_encryption.py",
        r'default_key_material = "([^"]+)"',
    ),
}


def _set_ci_variable(name: str, value: str, *, masked: bool) -> bool:
    flags = ["--protected"] + (["--masked"] if masked else [])
    for verb in ("set", "update"):
        result = subprocess.run(
            ["glab", "variable", verb, name, *flags], input=value, text=True, capture_output=True, check=False
        )
        if result.returncode == 0:
            return True
    return False


def _delete_ci_variable(name: str) -> str:
    """Delete one CI variable: "removed", "absent" (GitLab confirms it isn't there) or "failed".

    Fails closed: anything GitLab doesn't confirm (expired credentials, the wrong or missing project,
    a network error, a variable still there after the delete) is "failed", so a retired key is never
    reported gone while the next deploy would still pass it to the app. Absent means GitLab's own
    answer for this variable, ``404 Variable Not Found``: a project lookup that fails ("404 Project
    Not Found") is not that. Values are never printed or kept.
    """
    deleted = subprocess.run(["glab", "variable", "delete", name], text=True, capture_output=True, check=False)
    if deleted.returncode == 0:
        return "removed"
    looked = subprocess.run(
        ["glab", "api", f"projects/:id/variables/{name}"], text=True, capture_output=True, check=False
    )
    if looked.returncode != 0 and _api_message(looked.stdout) == "404 Variable Not Found":
        return "absent"
    return "failed"


def _api_message(body: str) -> str | None:
    try:
        answer = json.loads(body or "")
    except ValueError:
        return None
    return answer.get("message") if isinstance(answer, dict) else None


def _retired_key(env: str) -> str:
    path, pattern = RETIRED_SOURCES[env]
    source = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{RETIRED_FROM}:{path}"], text=True, capture_output=True, check=True
    ).stdout
    match = re.search(pattern, source, re.MULTILINE)
    if not match or hashlib.sha256(match.group(1).encode()).hexdigest() not in RETIRED_KEY_DIGESTS:
        raise SystemExit(f"Could not find the retired {env} at {RETIRED_FROM}:{path}")
    return match.group(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("check", "init", "push-ci", "push-previous", "drop-previous"))
    args = parser.parse_args(argv)

    if args.command == "push-previous":
        ok = all(_set_ci_variable(f"{env}_PREVIOUS_TEST", _retired_key(env), masked=False) for env in RETIRED_SOURCES)
        print(
            "Set XERO_TOKEN_ENCRYPTION_KEY_PREVIOUS_TEST and BACKUP_CODE_ENCRYPTION_KEY_PREVIOUS_TEST."
            if ok
            else "FAILED"
        )
        return 0 if ok else 1
    if args.command == "drop-previous":
        failed = []
        for env in RETIRED_SOURCES:
            name = f"{env}_PREVIOUS_TEST"
            outcome = _delete_ci_variable(name)
            print(f"{name}: {dict(removed='removed', absent='already absent').get(outcome, 'NOT REMOVED')}")
            if outcome == "failed":
                failed.append(name)
        if failed:
            print(
                f"FAILED: {', '.join(failed)} may still be set, so the next deploy would still accept the retired "
                "keys. Check `glab auth status` and run drop-previous again."
            )
            return 1
        return 0

    database_password = prod_secrets._database_password()
    os.environ["KEEPASS_PASSWORD"] = database_password
    failures = 0
    for secret in SECRETS if args.command == "push-ci" else SECRETS + HOST_SECRETS:
        present = prod_secrets.exists(secret.entry, database_password)
        if args.command == "push-ci":
            value = local_secrets.get_keepass_entry(entry_name=secret.entry).get("Password", "").strip()
            if not present or len(value) < 32:
                status = "MISSING - run `init` first"
            else:
                status = "copied" if _set_ci_variable(f"{secret.env}_TEST", value, masked=True) else "FAILED to copy"
        elif present:
            status = "present"
        elif args.command == "init":
            status = "created" if prod_secrets.create(secret, secret.generate(), database_password) else "FAILED"
        else:
            status = "missing - `init` will generate it"
        failures += status.startswith(("MISSING", "FAILED"))
        print(f"{secret.env + '_TEST':<36} {secret.entry:<52} {status}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
