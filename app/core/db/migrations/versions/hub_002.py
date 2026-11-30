"""Give every existing custom role the three Producer Hub permissions, except Auditor-based ones.

Spec ``.agents/specs/producer-hub.md`` (A1, founder decision 2026-11-28): Hub is on for every role but
Auditor. Built-in roles get the permissions in code (``access_policy.ROLE_PERMISSIONS``); custom roles
store theirs in ``org_roles.permissions``, so they get them here. Safe to re-run: a role that already
holds a permission is skipped. The downgrade removes exactly these three strings from every role (an
admin's later ticks included, which is the intent when Hub is rolled back) and nothing else.
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "hub_002"
down_revision = "hub_001"
branch_labels = None
depends_on = None

HUB_PERMISSIONS = ["hub.access", "hub.publish", "hub.manage"]


def upgrade():
    # One statement: add the three, de-duplicated, to every role not based on Auditor.
    op.execute(
        sa.text(
            "UPDATE org_roles SET permissions = ("
            "  SELECT jsonb_agg(DISTINCT p ORDER BY p) FROM jsonb_array_elements_text("
            "    permissions || CAST(:hub AS jsonb)) AS p"
            ") WHERE base_role <> 'auditor' AND NOT (permissions @> CAST(:hub AS jsonb))"
        ).bindparams(hub=json.dumps(HUB_PERMISSIONS))
    )


def downgrade():
    op.execute(
        sa.text(
            "UPDATE org_roles SET permissions = permissions - CAST(:hub AS text[]) WHERE permissions ?| CAST(:hub AS text[])"
        ).bindparams(hub=list(HUB_PERMISSIONS))
    )
