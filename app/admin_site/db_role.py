"""The staff admin site's own database role, and exactly what it may do (WB ADMIN-DB-ROLE).

The customer app owns the database (``workflow_rw``). The admin site signs in as ``workflow_admin``
instead, which may use only the tables listed here. Everything else (stock, batches, customers,
invoices, Xero tokens, creating or altering tables) Postgres refuses, whatever the site's code asks for.

There are two such logins, used in turn (``ROLES``). ``scripts/run_admin.sh`` applies this list to the one the
running site is **not** using, moves the site to it, and only then switches the old one off (``retire_role``). So a
deploy never changes what the running site may do, and one that fails or is stopped leaves that site working.
**When the admin site starts using another table, add it here.** Until then the page fails with
"permission denied", and ``tests/test_admin_db_role.py`` fails first.

**What this does not stop.** Helping people sign in is the site's job, so it can add a person to an
organisation, change anyone's password, email, role and invite, and clear their 2FA. Someone who took over
the site could use that to sign in to the customer app as an organisation's admin and see and change what
that admin can, but cannot read the previous password hash. The role closes the direct route: reading
or changing customers' records from the admin site itself. It can also mark an organisation that is already
closing to be erased now; the erasing is done by the customer app's daily job, where that is switched on.

A role belongs to the whole Postgres server and needs a password, so this is not a migration.
"""

from __future__ import annotations

from psycopg2 import sql
from psycopg2.extensions import encrypt_password

ROLE = "workflow_admin"
ROLES = (ROLE, "workflow_admin_2")
MIN_PASSWORD_LENGTH = 32

# Table -> what the site may do with every column.
TABLES: dict[str, tuple[str, ...]] = {
    # The site's own: staff sign-in, and notes and documents about customers
    "admin_identities": ("SELECT", "INSERT", "UPDATE"),
    "admin_passkeys": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "revoked_admin_sessions": ("SELECT", "INSERT", "DELETE"),
    "admin_access_events": ("SELECT", "INSERT"),  # and counting a repeated refusal, below
    "admin_org_notes": ("SELECT", "INSERT", "DELETE"),
    "admin_org_documents": ("SELECT", "INSERT", "DELETE"),
    "webauthn_login_challenges": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    # Organisations and people
    "organisations": ("SELECT", "INSERT"),  # and the changes below
    "org_closures": ("SELECT",),
    # The Demo page lists the demos. Resetting one deletes and builds an organisation, which needs the customer
    # app's login, so demo.py refuses it on this role.
    "demo_organisations": ("SELECT",),
    "sites": ("SELECT", "INSERT"),
    "users": ("INSERT",),  # and the changes below
    "feature_subscriptions": ("SELECT", "INSERT", "UPDATE"),
    # No UPDATE or DELETE: the site can't rewrite what it or anyone else did.
    "audit_logs": ("SELECT", "INSERT"),
    # What a person signs in with. Staff remove these; only the customer app creates them.
    "two_factor_backup_codes": ("DELETE",),
    "trusted_devices": ("SELECT", "DELETE"),
    "user_passkeys": ("SELECT", "DELETE"),
    "user_identities": ("SELECT", "DELETE"),
    # Disconnecting Xero
    "xero_tenants": ("SELECT", "UPDATE"),
    # What a customer pays biz-e, and only the invoices biz-e sent them (a view: admin_billing_invoices_001).
    # Never ``xero_invoices`` itself, which also holds every customer's own sales.
    "org_billing": ("SELECT",),  # and setting the plan, below
    "org_billing_invoices": ("SELECT",),
    "admin_billing_invoices": ("SELECT",),
    # The Overview page shows the schema version
    "alembic_version": ("SELECT",),
}

# Table -> privilege -> columns, where the whole table would be more than the site needs.
COLUMNS: dict[str, dict[str, tuple[str, ...]]] = {
    # One row counts the same refusal repeated that day. Who, when and why can't be changed.
    "admin_access_events": {"UPDATE": ("attempts", "last_at")},
    # Renaming, suspending, cancelling a closure, and marking one to be erased at the next daily run.
    "organisations": {"UPDATE": ("name", "status", "updated_at")},
    "org_closures": {"UPDATE": ("status", "cancelled_at", "cancelled_by", "grace_until", "erased_by")},
    "two_factor_backup_codes": {"SELECT": ("org_id", "user_id")},
    # What a customer calls a role it made, to say which one somebody has. Not what the role can do.
    "org_roles": {"SELECT": ("id", "org_id", "name")},
    "users": {
        "SELECT": (
            "org_id",
            "id",
            "email",
            "phone_number",
            "first_name",
            "last_name",
            "role",
            "is_active",
            "created_at",
            "two_factor_enabled",
            "session_timeout_minutes",
            "session_generation",
            "access_expires_at",
            "custom_role_id",
            "invite_token_hash",
            "invite_expires_at",
            "failed_login_attempts",
            "account_locked_until",
        ),
        "UPDATE": (
            # These can let someone in: see "What this does not stop" above.
            "password_hash",  # reset password
            "totp_secret",  # reset 2FA (cleared, but Postgres can't tell clearing from setting)
            "two_factor_enabled",
            "email",
            "role",
            "invite_token_hash",
            "invite_expires_at",
            "is_active",
            "access_expires_at",
            # Unlocking an account, and ending someone's sessions.
            "failed_login_attempts",
            "account_locked_until",
            "session_generation",
        ),
    },
    # Setting the plan. The site can't choose whose invoices a customer sees (issuer_contact_id).
    "org_billing": {
        "INSERT": ("org_id", "period", "created_at", "updated_at"),
        "UPDATE": ("plan_name", "price", "period", "next_invoice_on", "billing_day", "updated_at"),
    },
    # Whether biz-e's own invoice details are filled in. Never anyone's bank details.
    "sales_invoice_settings": {"SELECT": ("org_id", "legal_name", "gst_registered", "gst_number")},
    # Marking a connection invalid. The sealed tokens themselves stay unreadable.
    "xero_oauth_tokens": {"SELECT": ("org_id", "is_valid"), "UPDATE": ("is_valid", "updated_at")},
    # Ending access when an organisation is suspended or a person is deactivated.
    "hub_members": {
        "SELECT": ("id", "user_id", "org_id", "is_active"),
        "UPDATE": ("is_active", "updated_at"),
    },
    "contract_portal_sessions": {"SELECT": ("org_id", "revoked_at"), "UPDATE": ("revoked_at",)},
}


class RoleError(RuntimeError):
    """The role can't be created, or the site isn't signed in as it. Safe to print."""


def _begin(cur, name: str) -> str:
    """Take the lock every change to the logins takes, and refuse to work as one of them. Returns the database."""
    if name not in ROLES:
        raise RoleError(f"{name} is not one of the admin site's logins.")
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended('admin-site-db-role', 0))")
    cur.execute("SELECT current_user, current_database()")
    user, database = cur.fetchone()
    if user in ROLES:
        raise RoleError(f"Run this as the database owner, not as {user}.")
    return database


def _take_everything_away(cur, name: str, database: str) -> None:
    role = sql.Identifier(name)
    cur.execute(
        "SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid WHERE m.member = %s::regrole",
        (name,),
    )
    statements = [sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(other), role) for (other,) in cur.fetchall()]
    statements += [
        sql.SQL("REVOKE ALL ON ALL {} IN SCHEMA public FROM {}").format(sql.SQL(objects), role)
        for objects in ("TABLES", "SEQUENCES", "FUNCTIONS")
    ]
    statements += [
        sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(role),
        sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(sql.Identifier(database), role),
    ]
    cur.execute(sql.SQL("; ").join(statements))


def retire_role(conn, name: str) -> None:
    """Switch off the login the site has moved away from: no sign-in, no password, no permissions.

    ``conn`` is the database owner's. One transaction, and safe to run again. The role itself stays, for the next
    deploy to use (``apply_role`` switches it back on); dropping it could fail on a server with other databases.
    """
    with conn, conn.cursor() as cur:
        database = _begin(cur, name)
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
        if cur.fetchone() is None:
            return
        cur.execute(sql.SQL("ALTER ROLE {} NOLOGIN PASSWORD NULL").format(sql.Identifier(name)))
        _take_everything_away(cur, name, database)


def apply_role(conn, password: str | None, name: str = ROLE) -> None:
    """Create the login if it is missing and make its password and permissions exactly these.

    ``conn`` is a psycopg2 connection to the application database as its owner. One transaction: a
    failure leaves the role as it was, so a site already using it keeps working. Safe to run again.
    ``password`` None leaves the password alone (tests).
    """
    if password is not None and len(password) < MIN_PASSWORD_LENGTH:
        raise RoleError(f"The admin site's database password must be at least {MIN_PASSWORD_LENGTH} characters.")
    role = sql.Identifier(name)
    with conn, conn.cursor() as cur:
        database = _begin(cur, name)
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
        if cur.fetchone() is None:
            cur.execute(sql.SQL("CREATE ROLE {}").format(role))
        cur.execute(
            sql.SQL("ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS").format(role)
        )
        if password is not None:
            # Hashed here, so the password itself never reaches the server or its statement log.
            hashed = encrypt_password(password, name, scope=conn, algorithm="scram-sha-256")
            cur.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(role, sql.Literal(hashed)))
        # Start from nothing: a permission taken off the list above goes away on the next deploy.
        _take_everything_away(cur, name, database)
        statements = [
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(database), role),
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role),
        ]
        statements += [
            sql.SQL("GRANT {} ON public.{} TO {}").format(
                sql.SQL(", ").join(map(sql.SQL, privileges)), sql.Identifier(table), role
            )
            for table, privileges in TABLES.items()
        ]
        statements += [
            sql.SQL("GRANT {} ({}) ON public.{} TO {}").format(
                sql.SQL(privilege), sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(table), role
            )
            for table, grants in COLUMNS.items()
            for privilege, columns in grants.items()
        ]
        cur.execute(sql.SQL("; ").join(statements))
        _support_functions(cur, role)


def require_restricted_role(conn) -> str:
    """Raise unless this connection is signed in as one of the site's own, limited logins with all it needs.
    Returns which.

    ``scripts/run_admin.sh`` runs this from the new image before it stops the running site, and the site
    runs it again as it starts, so a wrong setting can't quietly run it with the customer app's access.
    ``conn`` is a psycopg2 connection.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT current_user, r.rolsuper OR r.rolcreaterole OR r.rolbypassrls, "
            "EXISTS (SELECT 1 FROM pg_class c WHERE c.relowner = r.oid) "
            "FROM pg_roles r WHERE r.rolname = current_user"
        )
        user, powerful, owns = cur.fetchone()
        if user not in ROLES or powerful or owns:
            raise RoleError(
                f"The admin site must sign in to the database as {ROLE}, with no wider rights; it is signed in as "
                f"{user}. Deploy it with scripts/run_admin.sh, which creates the role."
            )
        cur.execute("""
            SELECT has_column_privilege('public.users', 'password_hash', 'SELECT')
                OR has_column_privilege('public.users', 'totp_secret', 'SELECT')
                OR has_column_privilege('public.two_factor_backup_codes', 'encrypted_code', 'SELECT')
        """)
        if cur.fetchone()[0]:
            raise RoleError("The staff login can read sign-in secrets. Reapply the admin role.")
        needed = [(table, None, privilege) for table, privileges in TABLES.items() for privilege in privileges]
        needed += [
            (table, column, privilege)
            for table, grants in COLUMNS.items()
            for privilege, columns in grants.items()
            for column in columns
        ]
        cur.execute(
            "SELECT privilege || ' on ' || tab || coalesce('.' || col, '') "
            "FROM unnest(%s::text[], %s::text[], %s::text[]) WITH ORDINALITY AS needed(tab, col, privilege, n) "
            "WHERE NOT CASE WHEN col IS NULL THEN has_table_privilege('public.' || tab, privilege) "
            "ELSE has_column_privilege('public.' || tab, col, privilege) END ORDER BY n",
            tuple(map(list, zip(*needed, strict=True))),
        )
        missing = [name for (name,) in cur.fetchall()]
        if missing:
            raise RoleError(f"{user} is missing permissions: {', '.join(missing)}. Run scripts/run_admin.sh.")
    return user


def _support_functions(cur, role) -> None:
    """Owner-only table reads. Only the restricted logins get the two narrow entry points.

    Both logins share these, and the running site may be calling them while a deploy replaces them. Keep the names,
    arguments and columns the same, or add a new function: changing one in place could break that site.
    """
    cur.execute("""
        CREATE OR REPLACE FUNCTION public.admin_signin_state(tenant uuid, person uuid)
        RETURNS TABLE(has_password boolean, has_totp boolean)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT coalesce(password_hash, '') <> '', coalesce(totp_secret, '') <> ''
              FROM public.users WHERE org_id = tenant AND id = person
        $$;
        CREATE OR REPLACE FUNCTION public.admin_recovery_codes(tenant uuid, person uuid, actor text)
        RETURNS TABLE(encrypted_code varchar, consumed boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF nullif(trim(actor), '') IS NULL THEN
                RAISE EXCEPTION 'Staff identity required';
            END IF;
            RETURN QUERY
                SELECT c.encrypted_code::varchar, c.consumed FROM public.two_factor_backup_codes c
                JOIN public.users u ON u.id = c.user_id AND u.org_id = c.org_id
                WHERE c.org_id = tenant AND c.user_id = person AND u.two_factor_enabled
                ORDER BY c.created_at, c.id;
            IF FOUND THEN
                INSERT INTO public.audit_logs(id, org_id, action, entity, entity_id, meta_data, timestamp)
                VALUES (gen_random_uuid(), tenant, 'platform_admin.view_backup_codes', 'user', person,
                        json_build_object('platform_admin', actor, 'email',
                                          (SELECT u.email FROM public.users u WHERE u.id = person)), now());
            END IF;
        END
        $$;
        REVOKE ALL ON FUNCTION public.admin_signin_state(uuid, uuid),
            public.admin_recovery_codes(uuid, uuid, text) FROM PUBLIC
    """)
    cur.execute(
        sql.SQL("""
        GRANT EXECUTE ON FUNCTION public.admin_signin_state(uuid, uuid),
            public.admin_recovery_codes(uuid, uuid, text) TO {}
    """).format(role)
    )
