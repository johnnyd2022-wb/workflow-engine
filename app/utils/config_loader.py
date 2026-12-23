import configparser
import hashlib
import os
import sys
from pathlib import Path
from typing import Any

from app.observability import get_logger
from app.utils.backend_transport import BackendTransport

LOGGER = get_logger(__name__)

# ENVIRONMENT tokens that select the production configuration. Two spellings live
# in the tree today: Dockerfile.multi sets ENVIRONMENT=production, scripts/run_prod.sh
# sets ENVIRONMENT=prod. Both must be treated as production when resolving database
# credentials, or a `prod` deploy would silently read the tracked config file.
PRODUCTION_ENVIRONMENTS = frozenset({"prod", "production"})

# Keys that were once committed to this repository (the old development fallbacks for the session key,
# the Xero token key and the 2FA backup-code key). They are public, so no environment accepts one as a
# current key. A deployment may still name one as a *previous* key (``<NAME>_PREVIOUS``) while stored
# values are re-encrypted with ``workflow rotate-encryption-keys``. Kept as SHA-256 digests so the values
# themselves are no longer in the source.
RETIRED_KEY_DIGESTS = frozenset(
    {
        "78a6c76148cb9a58742db50123c5c63dde01cdcadb51683eaad0dc44ae9569b9",
        "0c12d4de7dcc875ee8fda14372d6edaa123f0c835d3c977d26b63a34d569f21b",
    }
)


def is_retired_key(value: str) -> bool:
    """True when ``value`` is one of the keys that used to be committed to this repository."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest() in RETIRED_KEY_DIGESTS


class Config:
    """Configuration loader for environment-specific settings"""

    @property
    def backend_transport(self) -> BackendTransport:
        """The PostgreSQL and be-cache transport (BE_BACKEND_TRANSPORT), read once per Config.

        Lazily created so a Config built without __init__ (tests use Config.__new__) still has one.
        """
        transport = getattr(self, "_backend_transport", None)
        if transport is None:
            transport = self._backend_transport = BackendTransport.from_environment()
        return transport

    def __init__(self):
        self._backend_transport: BackendTransport | None = BackendTransport.from_environment()
        self.config = configparser.ConfigParser()
        self.environment = os.getenv("ENVIRONMENT", "local")
        self._keepass_creds: dict | None = None
        self._xero_keepass_creds: dict | None = None
        self._google_keepass_creds: dict[str, str] = {}
        self._session_keepass_key = ""
        self._observability_keepass_creds: dict[str, str] = {}
        self.load_config()
        self._load_keepass_creds()

    def load_config(self):
        """Load configuration based on environment"""
        # Get the app directory (where this module is located)
        # This works regardless of the current working directory
        app_dir = Path(__file__).parent.parent
        config_file = app_dir / "config" / f"{self.environment}.ini"

        if not config_file.exists():
            raise FileNotFoundError(f"Configuration file {config_file} not found")

        self.config.read(config_file)
        LOGGER.info(
            "config_loaded",
            extra={"environment": self.environment, "config_file": str(config_file)},
        )

    def _load_keepass_creds(self):
        """Attempt to load database credentials from KeePassXC"""
        # Database creds: KeePassXC local override only.
        if self.environment == "local":
            try:
                # Import the keepass function from scripts
                scripts_dir = Path(__file__).parent.parent.parent / "scripts"
                if (scripts_dir / "local_secrets.py").exists():
                    sys.path.insert(0, str(scripts_dir))
                    from local_secrets import get_keepass_entry

                    # Enable verbose logging if KEEPASS_VERBOSE env var is set
                    verbose = os.getenv("KEEPASS_VERBOSE", "").lower() in ("1", "true", "yes")
                    creds = get_keepass_entry(verbose=verbose)
                    if creds and "Password" in creds:
                        password = creds["Password"]
                        # Only use KeePassXC if we got a valid password (not empty or "PROTECTED")
                        if password and password != "PROTECTED" and password.strip():
                            self._keepass_creds = creds
                            LOGGER.info("keepass_db_credentials_loaded")
                        else:
                            if verbose:
                                LOGGER.warning(
                                    "keepass_password_not_usable",
                                    extra={"password_value": password},
                                )
                            else:
                                LOGGER.info("keepass_db_credentials_unavailable")
                    else:
                        if verbose:
                            LOGGER.warning("keepass_response_unexpected", extra={"response": str(creds)})
                        else:
                            LOGGER.info("keepass_db_credentials_unavailable")
            except Exception as e:
                # Log error if verbose, otherwise silently fail and use config file
                if os.getenv("KEEPASS_VERBOSE", "").lower() in ("1", "true", "yes"):
                    LOGGER.warning("keepass_error", extra={"error": str(e)})
                else:
                    LOGGER.info("keepass_db_credentials_unavailable")

        # Load Xero platform credentials from KeePassXC (local only)
        if self.environment == "local":
            try:
                scripts_dir = Path(__file__).parent.parent.parent / "scripts"
                if (scripts_dir / "local_secrets.py").exists():
                    sys.path.insert(0, str(scripts_dir))
                    from local_secrets import get_keepass_entry

                    verbose = os.getenv("KEEPASS_VERBOSE", "").lower() in ("1", "true", "yes")
                    id_entry = get_keepass_entry(entry_name="xero_client_id", verbose=verbose)
                    secret_entry = get_keepass_entry(entry_name="xero_client_secret", verbose=verbose)
                    client_id = id_entry.get("Password", "") if id_entry else ""
                    client_secret = secret_entry.get("Password", "") if secret_entry else ""
                    if client_id and client_secret:
                        self._xero_keepass_creds = {"client_id": client_id, "client_secret": client_secret}
                        LOGGER.info("keepass_xero_credentials_loaded")
            except Exception:
                pass  # silently fall back to env var / ini

        # Host runs of local/test can read KeePassXC. Containers use injected env vars.
        # Skip entries already supplied by the deployment environment.
        if self.environment in {"local", "test"} and self.getboolean("google_sign_in", "enabled", False):
            try:
                from scripts.local_secrets import get_keepass_entry

                for key in ("client_id", "client_secret"):
                    if self._clean_config_secret(os.getenv(f"GOOGLE_{key.upper()}")):
                        continue
                    entry_name = self.get("google_sign_in", f"keepass_{key}_entry", f"workflow-engine/google/{key}")
                    entry = get_keepass_entry(entry_name=entry_name)
                    value = entry.get("Password", "").strip() if entry else ""
                    if value and value != "PROTECTED":
                        self._google_keepass_creds[key] = value
            except Exception:
                LOGGER.info("keepass_google_credentials_unavailable")

        # Browser telemetry uses a public project key, but keeping it in the
        # local KeePassXC database avoids another secret-bearing shell/env file.
        # The test environment deliberately uses the same local stack when its
        # browser telemetry is enabled.
        if self.environment in {"local", "test"}:
            try:
                scripts_dir = Path(__file__).parent.parent.parent / "scripts"
                if (scripts_dir / "local_secrets.py").exists():
                    sys.path.insert(0, str(scripts_dir))
                    from local_secrets import get_keepass_entry

                    entry = get_keepass_entry(entry_name=self.keepass_posthog_project_api_key_entry)
                    api_key = entry.get("Password", "").strip() if entry else ""
                    if api_key and api_key != "PROTECTED":
                        self._observability_keepass_creds["posthog_project_api_key"] = api_key
                        LOGGER.info("keepass_posthog_project_api_key_loaded")
            except Exception:
                LOGGER.info("keepass_posthog_project_api_key_unavailable")

    def get(self, section: str, key: str, fallback: Any = None) -> str:
        """Get a configuration value"""
        return self.config.get(section, key, fallback=fallback)

    def getboolean(self, section: str, key: str, fallback: bool = False) -> bool:
        """Get a boolean configuration value"""
        return self.config.getboolean(section, key, fallback=fallback)

    def getint(self, section: str, key: str, fallback: int = 0) -> int:
        """Get an integer configuration value"""
        return self.config.getint(section, key, fallback=fallback)

    def getfloat(self, section: str, key: str, fallback: float = 0.0) -> float:
        """Get a float configuration value"""
        return self.config.getfloat(section, key, fallback=fallback)

    @staticmethod
    def _clean_config_secret(value: str | None) -> str:
        if value is None:
            return ""
        return str(value).strip().strip("\"'").strip()

    @property
    def environment(self) -> str:
        return self._environment

    @environment.setter
    def environment(self, value: str):
        self._environment = value

    @property
    def debug(self) -> bool:
        return self.getboolean("app", "debug", False)

    @property
    def session_secret_key(self) -> str:
        """Load a stable private key shared by all workers in this environment."""
        value = self._clean_config_secret(os.getenv("FLASK_SECRET_KEY"))
        if not value and self.environment in {"local", "test"}:
            value = getattr(self, "_session_keepass_key", "")
            if not value:
                from scripts.local_secrets import get_keepass_entry

                entry_name = self.get(
                    "app",
                    "keepass_session_secret_entry",
                    f"workflow-engine/FLASK_SECRET_KEY_{self.environment.upper()}",
                )
                entry = get_keepass_entry(entry_name=entry_name)
                value = self._clean_config_secret(entry.get("Password")) if entry else ""
                self._session_keepass_key = value
        if len(value.encode("utf-8")) < 32 or value == "PROTECTED" or is_retired_key(value):
            raise RuntimeError(
                "A strong session-signing key is required. Set FLASK_SECRET_KEY to a random secret of at least "
                "32 bytes, or provision the configured KeePassXC entry for local/test."
            )
        return value

    @property
    def is_production(self) -> bool:
        """True when running with production config, under either spelling (``prod`` or ``production``).

        ``scripts/run_prod.sh`` and the production image both use ``prod``, which is also the name
        of the config file; before this accepted both, a ``prod`` deployment was not treated as
        production by the code that asks.
        """
        return self._is_production_env

    @property
    def _is_production_env(self) -> bool:
        """True for either production spelling (``production`` or ``prod``).

        Used only for database-credential resolution, where a tracked-file fallback
        must never apply. Deliberately broader than :attr:`is_production`.
        """
        return (self.environment or "").strip().lower() in PRODUCTION_ENVIRONMENTS

    @property
    def host(self) -> str:
        return self.get("app", "host", "localhost")

    @property
    def port(self) -> int:
        return self.getint("app", "port", 5000)

    def _private_db_override(self, name: str) -> str | None:
        """``$BIZE_PRIVATE_DB_HOST`` / ``_PORT``: point a *private* DB run at another Postgres.

        Only the SQL sweep's throwaway ``pg_stat_statements`` server uses it (scripts/sql_sweep.py
        ``--pgss``). It applies in the local and test environments and only when ``PYTEST_XDIST_WORKER``
        names a private copy, so it can never move the shared test DB or anything in production.
        """
        if self.environment not in {"local", "test"} or not os.getenv("PYTEST_XDIST_WORKER"):
            return None
        return os.getenv(f"BIZE_PRIVATE_DB_{name}") or None

    @property
    def db_host(self) -> str:
        return self._private_db_override("HOST") or os.getenv(
            "BE_POSTGRES_HOST", self.get("database", "host", "localhost")
        )

    @property
    def db_port(self) -> int:
        override = self._private_db_override("PORT")
        return int(override) if override else int(os.getenv("BE_POSTGRES_PORT", self.getint("database", "port", 5432)))

    @property
    def db_name(self) -> str:
        name = self.get("database", "name", "workflow-engine-test-db")
        # Each pytest-xdist worker gets its own copy of the test database (tests/conftest.py
        # creates it), so parallel workers never see each other's rows. Never applies outside
        # the local and test environments.
        worker = os.getenv("PYTEST_XDIST_WORKER")
        if worker and self.environment in {"local", "test"}:
            return f"{name}_{worker}"
        return name

    @property
    def db_user(self) -> str:
        # A deployed process with a database login of its own: the staff admin site (scripts/run_admin.sh).
        own_login = self._clean_config_secret(os.getenv("BIZE_DB_USER"))
        if own_login and self.environment != "local":
            return own_login
        # For test environment, check for environment variable first
        if self.environment == "test":
            use_env_var = self.getboolean("database", "use_env_var", False)
            if use_env_var:
                env_user = os.getenv("POSTGRES_USER")
                if env_user:
                    return env_user
        # Try KeePassXC first (for local environment), fallback to config file
        if self._keepass_creds and "Username" in self._keepass_creds:
            return self._keepass_creds["Username"]
        return self.get("database", "user", "postgres")

    @property
    def db_password(self) -> str:
        # For test environment, check for environment variable first
        if self.environment == "test":
            use_env_var = self.getboolean("database", "use_env_var", False)
            if use_env_var:
                # Check both POSTGRES_PASSWORD and POSTGRES_PASSWORD_TEST for compatibility
                env_password = os.getenv("POSTGRES_PASSWORD") or os.getenv("POSTGRES_PASSWORD_TEST")
                if env_password and not self.backend_transport.explicit:
                    # Legacy launchers sometimes pass shell quotes as part of the value.
                    env_password = env_password.strip("\"'")
                if env_password:
                    return env_password
        # Production must never read a database password from a tracked config file.
        # Require it from the deployment environment (POSTGRES_PASSWORD) and fail
        # fast at startup if it is absent -- a missing secret is a deployment
        # failure, not a reason to fall back to app/config/prod.ini.
        if self._is_production_env:
            raw_password = os.getenv("POSTGRES_PASSWORD")
            env_password = raw_password if self.backend_transport.explicit else self._clean_config_secret(raw_password)
            if env_password and env_password != "PROTECTED":
                return env_password
            raise RuntimeError(
                "Production database password is not configured: set the "
                "POSTGRES_PASSWORD environment variable from the deployment secret "
                "store. app/config/prod.ini must not carry a database credential."
            )
        # Try KeePassXC first (for local environment), fallback to config file
        if self._keepass_creds and "Password" in self._keepass_creds:
            return self._keepass_creds["Password"]
        return self.get("database", "password", "")

    @property
    def google_client_id(self) -> str:
        return self._clean_config_secret(os.getenv("GOOGLE_CLIENT_ID") or self._google_keepass_creds.get("client_id"))

    @property
    def google_client_secret(self) -> str:
        return self._clean_config_secret(
            os.getenv("GOOGLE_CLIENT_SECRET") or self._google_keepass_creds.get("client_secret")
        )

    @property
    def google_redirect_uri(self) -> str:
        return self._clean_config_secret(
            os.getenv("GOOGLE_REDIRECT_URI") or self.get("google_sign_in", "redirect_uri", "")
        )

    @property
    def xero_webhook_key(self) -> str:
        """Webhook signing keys are per Xero app. Never reuse OAuth credentials or another environment's key."""
        variable = "XERO_WEBHOOK_KEY" if self.is_production else f"XERO_WEBHOOK_KEY_{self.environment.upper()}"
        return self._clean_config_secret(os.getenv(variable))

    @property
    def xero_client_id(self) -> str:
        if self.environment == "test":
            return self._clean_config_secret(
                os.getenv("xero_client_id_test")
                or os.getenv("XERO_CLIENT_ID_TEST")
                or self.get("xero", "client_id", "")
            )
        if self._xero_keepass_creds:
            return self._clean_config_secret(self._xero_keepass_creds["client_id"])
        return self._clean_config_secret(os.getenv("XERO_CLIENT_ID") or self.get("xero", "client_id", ""))

    @property
    def xero_client_secret(self) -> str:
        if self.environment == "test":
            return self._clean_config_secret(
                os.getenv("xero_client_secret_test")
                or os.getenv("XERO_CLIENT_SECRET_TEST")
                or self.get("xero", "client_secret", "")
            )
        if self._xero_keepass_creds:
            return self._clean_config_secret(self._xero_keepass_creds["client_secret"])
        return self._clean_config_secret(os.getenv("XERO_CLIENT_SECRET") or self.get("xero", "client_secret", ""))

    @property
    def xero_redirect_uri(self) -> str:
        return self._clean_config_secret(os.getenv("XERO_REDIRECT_URI") or self.get("xero", "redirect_uri", ""))

    def _encryption_key(self, env_name: str, entry_setting: str) -> str:
        """A data-encryption key: ``env_name`` from the environment, else (local and test only) KeePassXC.

        Never a tracked config file, and never a built-in default. The KeePassXC entry is named by
        ``[app] <entry_setting>`` (default ``workflow-engine/<env_name>_<ENV>``). Local and test share the
        ``workflow-engine-test`` database, so ``local.ini`` names the ``_TEST`` entries: both must open the
        same stored values. A missing, short or retired key stops the caller with an error naming the key.
        """
        value = self._clean_config_secret(os.getenv(env_name))
        if not value and not self._is_production_env and self.environment in {"local", "test"}:
            entry = self.get("app", entry_setting, f"workflow-engine/{env_name}_{self.environment.upper()}")
            value = self._keepass_secret(entry)
        if value == "PROTECTED" or len(value.encode("utf-8")) < 32 or is_retired_key(value):
            where = (
                "from the deployment secret store; it is never read from a tracked config file"
                if self._is_production_env
                else f"or provision the KeePassXC entry named by [app] {entry_setting} (scripts/test_secrets.py init)"
            )
            raise RuntimeError(
                f"A strong {env_name} is required: set it to a random secret of at least 32 bytes {where}."
            )
        return value

    def _previous_keys(self, env_name: str) -> tuple[str, ...]:
        """Keys that still open stored values but never seal new ones (``<env_name>_PREVIOUS``), for rotation."""
        value = self._clean_config_secret(os.getenv(f"{env_name}_PREVIOUS"))
        return (value,) if value else ()

    def _keepass_secret(self, entry_name: str) -> str:
        """An entry's password from KeePassXC, read once per process ("" when absent)."""
        cache = getattr(self, "_keepass_secret_cache", None)
        if cache is None:
            cache = self._keepass_secret_cache = {}
        if entry_name not in cache:
            try:
                from scripts.local_secrets import get_keepass_entry

                entry = get_keepass_entry(entry_name=entry_name)
            except Exception:
                entry = {}
            cache[entry_name] = self._clean_config_secret(entry.get("Password")) if entry else ""
        return cache[entry_name]

    @property
    def xero_token_secret(self) -> str:
        """Secret the Xero OAuth tokens at rest are sealed under (``XERO_TOKEN_ENCRYPTION_KEY``).

        Production reads the environment only. Local and test read the environment, else KeePassXC
        (``[app] keepass_xero_token_key_entry``). Every environment refuses a missing, weak or retired key.
        """
        return self._encryption_key("XERO_TOKEN_ENCRYPTION_KEY", "keepass_xero_token_key_entry")

    @property
    def xero_token_previous_secrets(self) -> tuple[str, ...]:
        """Older Xero token keys that still open stored tokens during a rotation."""
        return self._previous_keys("XERO_TOKEN_ENCRYPTION_KEY")

    @property
    def backup_code_encryption_key(self) -> str:
        """Key the 2FA backup codes are sealed under (``BACKUP_CODE_ENCRYPTION_KEY``), resolved like the Xero key."""
        return self._encryption_key("BACKUP_CODE_ENCRYPTION_KEY", "keepass_backup_code_key_entry")

    @property
    def backup_code_previous_keys(self) -> tuple[str, ...]:
        """Older backup-code keys that still open stored codes during a rotation."""
        return self._previous_keys("BACKUP_CODE_ENCRYPTION_KEY")

    @property
    def sender_email(self) -> str:
        return self.get("email", "sender_email", "")

    @property
    def receiver_email(self) -> str:
        return self.get("email", "receiver_email", "")

    @property
    def support_email(self) -> str:
        return self.get("email", "support_email", "")

    @property
    def mcp_issuer(self) -> str:
        """The app's own public origin: the OAuth issuer for AI assistants (public MCP 8.2b)."""
        return (self.get("mcp", "issuer", "") or "").strip().rstrip("/")

    @property
    def mcp_resource(self) -> str:
        """The MCP server's URL: the audience every assistant token is bound to (RFC 8707)."""
        return (self.get("mcp", "resource", "") or "").strip()

    @property
    def valkey_password(self) -> str:
        """The shared rate-limit store's password (design review S4). Never logged.

        From ``VALKEY_PASSWORD`` (the deploy scripts pass it to the container), else for local and test
        from KeePassXC (``[ratelimit] keepass_password_entry``, default
        ``workflow-engine/VALKEY_PASSWORD_<ENV>``). Empty when neither has it.
        """
        value = self._clean_config_secret(os.getenv("VALKEY_PASSWORD"))
        if not value and self.environment in {"local", "test"}:
            value = self._valkey_keepass_password()
        return value

    def _valkey_keepass_password(self) -> str:
        cached = getattr(self, "_valkey_keepass_value", None)
        if cached is None:
            entry_name = self.get(
                "ratelimit", "keepass_password_entry", f"workflow-engine/VALKEY_PASSWORD_{self.environment.upper()}"
            )
            try:
                from scripts.local_secrets import get_keepass_entry

                entry = get_keepass_entry(entry_name=entry_name)
            except Exception:
                entry = {}
            cached = self._clean_config_secret(entry.get("Password")) if entry else ""
            if cached == "PROTECTED":
                cached = ""
            self._valkey_keepass_value = cached
        return cached

    @property
    def tenant_filter_mode(self) -> str:
        """What a web request that reads a tenant's table with no organisation set gets: ``raise``
        refuses the read, ``warn`` runs it and logs an error (app/core/db/tenant_filter.py). An
        environment that doesn't choose, or mistypes it, refuses."""
        value = self.config.get("security", "tenant_filter_mode", fallback="raise").strip().lower()
        return "warn" if value == "warn" else "raise"

    @property
    def mcp_bearer_internal_only(self) -> bool:
        """Accept an assistant's token only from the private network, never through Cloudflare.

        The MCP container calls the app over the Docker network (scripts/run_mcp.sh); a request
        that came through the edge carries ``CF-Connecting-IP``/``CF-Ray`` and is refused
        (design review S1). Off when unset, so local development needs nothing.
        """
        return self.getboolean("mcp", "bearer_internal_only", False)

    @property
    def invoice_button_enabled(self) -> bool:
        return self.getboolean("features", "invoice_button_enabled", False)

    @property
    def schedule_enabled(self) -> bool:
        return self.getboolean("features", "schedule_enabled", True)

    @property
    def docker_enabled(self) -> bool:
        return self.getboolean("docker", "enabled", False)

    @property
    def docker_container_name(self) -> str:
        return self.get("docker", "container_name", "whistlebird_db")

    @property
    def docker_image_name(self) -> str:
        return self.get("docker", "image_name", "postgres")

    @property
    def docker_host_port(self) -> int:
        return self.getint("docker", "host_port", 5432)

    @property
    def docker_container_port(self) -> int:
        return self.getint("docker", "container_port", 5432)

    @property
    def crm_enabled(self) -> bool:
        return self.getboolean("features", "crm_enabled", True)

    @property
    def compliant_enabled(self) -> bool:
        """Enable the Compliant product area without coupling it to the core tier."""
        return self.getboolean("features", "compliant_enabled", True)

    def hub_switch_default(self, switch: str) -> bool:
        """Platform default for a Producer Hub switch (spec producer-hub A14).

        ``switch`` is ``"hub"`` (the master switch) or a pillar: offers, feed, dms, groups, events,
        stories, or the anonymous writing switch. Off unless the ini says otherwise: prod.ini leaves them off, local/test turn them on.
        A per-org override in ``hub_org_settings`` beats this default either way.
        """
        key = "hub_enabled" if switch == "hub" else f"hub_{switch}_enabled"
        return self.getboolean("features", key, False)

    @property
    def operational_cases_enabled(self) -> bool:
        """Deployment-wide kill switch for the operational_cases capability (A1).

        When enabled, the capability is available to every organisation. Compliant is the
        only product area with a per-organisation subscription gate.
        """
        return self.getboolean("features", "operational_cases_enabled", False)

    @property
    def multi_site_enabled(self) -> bool:
        """Deployment gate for working at more than one site (GL-P07); off unless the ini says so.

        Each organisation also needs the ``multi_site`` subscription and its own switch
        (Settings, Sites): see app/core/db/site_entitlement.py.
        """
        return self.getboolean("features", "multi_site_enabled", False)

    @property
    def log_level(self) -> str:
        return self.get("observability", "log_level", "INFO")

    @property
    def log_format(self) -> str:
        return self.get("observability", "log_format", "json")

    @property
    def grafana_data_enabled(self) -> bool:
        """Allow sending server and browser observability data to Grafana."""
        return self.getboolean("observability", "grafana_data_enabled", False)

    @property
    def posthog_data_enabled(self) -> bool:
        """Allow sending browser analytics and replay data to PostHog."""
        return self.getboolean("observability", "posthog_data_enabled", False)

    @property
    def sql_profile_mode(self) -> str:
        """SQL profiler mode (off|counts|full); $BIZE_SQL_PROFILE overrides it (app/observability/sql_profile.py)."""
        return self.get("observability", "sql_profile", "off")

    @property
    def otel_enabled(self) -> bool:
        return self.getboolean("observability", "otel_enabled", True)

    @property
    def otel_service_name(self) -> str:
        return self.get("observability", "otel_service_name", "workflow-engine")

    @property
    def otel_sample_rate(self) -> float:
        return self.getfloat("observability", "otel_sample_rate", 0.1)

    @property
    def otel_exporter_endpoint(self) -> str:
        return self.get("observability", "otel_exporter_endpoint", "http://localhost:4317")

    @property
    def otel_exporter_protocol(self) -> str:
        return self.get("observability", "otel_exporter_protocol", "grpc")

    @property
    def otel_capture_metrics(self) -> bool:
        return self.getboolean("observability", "otel_capture_metrics", True)

    @property
    def rum_enabled(self) -> bool:
        return self.getboolean("observability", "rum_enabled", False)

    @property
    def rum_collector_url(self) -> str:
        return self.get("observability", "rum_collector_url", "/telemetry")

    @property
    def rum_sample_rate(self) -> float:
        return self.getfloat("observability", "rum_sample_rate", 1.0)

    @property
    def rum_mask_inputs(self) -> bool:
        return self.getboolean("observability", "rum_mask_inputs", True)

    @property
    def rum_faro_upstream(self) -> str:
        return self.get("observability", "rum_faro_upstream", "http://localhost:12347")

    @property
    def rum_posthog_upstream(self) -> str:
        return self.get("observability", "rum_posthog_upstream", "http://localhost:8000")

    @property
    def rum_posthog_capture_upstream(self) -> str:
        return self.get("observability", "rum_posthog_capture_upstream", self.rum_posthog_upstream)

    @property
    def rum_posthog_replay_upstream(self) -> str:
        return self.get("observability", "rum_posthog_replay_upstream", self.rum_posthog_upstream)

    @property
    def rum_posthog_feature_flags_upstream(self) -> str:
        return self.get("observability", "rum_posthog_feature_flags_upstream", self.rum_posthog_upstream)

    @property
    def rum_posthog_api_key(self) -> str:
        if self.environment in {"local", "test"}:
            return self._clean_config_secret(
                os.getenv("POSTHOG_PROJECT_API_KEY")
                or self._observability_keepass_creds.get("posthog_project_api_key")
                or self.get("observability", "rum_posthog_api_key", "")
            )
        return self._clean_config_secret(self.get("observability", "rum_posthog_api_key", ""))

    @property
    def keepass_posthog_project_api_key_entry(self) -> str:
        return self.get(
            "observability",
            "keepass_posthog_project_api_key_entry",
            "workflow-engine/observability/posthog_project_api_key",
        )

    @property
    def db_readonly_user(self) -> str:
        """Read-only database user (for reporting/read-only connections)"""
        # Try KeePassXC first (look for ReadonlyUsername or Notes field), fallback to config
        if self._keepass_creds:
            # Check if there's a readonly username in Notes or a separate field
            if "ReadonlyUsername" in self._keepass_creds:
                return self._keepass_creds["ReadonlyUsername"]
            # Could also parse Notes field if it contains readonly credentials
        return self.get("database", "readonly_user", self.db_user)

    @property
    def evidence_storage_root(self) -> str:
        """Root directory for evidence file storage (default: app-relative evidence_storage)."""
        return self.get("evidence", "storage_root", "")

    @property
    def evidence_max_file_size_mb(self) -> int:
        """Max evidence file size in MB (default 10)."""
        return self.getint("evidence", "max_file_size_mb", 10)

    @property
    def evidence_allowed_mime_types(self) -> list[str]:
        """Allowed MIME types for evidence (default: jpeg, png, pdf)."""
        raw = self.get("evidence", "allowed_mime_types", "image/jpeg,image/png,application/pdf")
        return [x.strip() for x in raw.split(",") if x.strip()]

    @property
    def process_docs_storage_root(self) -> str:
        """Root directory for process step documentation (SOP) file storage."""
        return self.get("process_docs", "storage_root", "")

    @property
    def process_docs_max_file_size_mb(self) -> int:
        """Max process doc file size in MB (default 20)."""
        return self.getint("process_docs", "max_file_size_mb", 20)

    @property
    def process_docs_allowed_mime_types(self) -> list[str]:
        """Allowed MIME types for process docs (PDF, Word, markdown, plain text; no images)."""
        raw = self.get(
            "process_docs",
            "allowed_mime_types",
            "application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document,text/markdown,text/plain",
        )
        return [x.strip() for x in raw.split(",") if x.strip()]

    @property
    def db_readonly_password(self) -> str:
        """Read-only database password (for reporting/read-only connections)"""
        # Try KeePassXC first (look for ReadonlyPassword or Notes field), fallback to config
        if self._keepass_creds:
            if "ReadonlyPassword" in self._keepass_creds:
                return self._keepass_creds["ReadonlyPassword"]
        return self.get("database", "readonly_password", self.db_password)


# Global config instance
config = Config()
