"""NAMEID-EXCISE: a Customs product profile is its workflow output, one profile per output.

Revision ID: nameid_excise_001
Revises: nameid_fifo_backfill_001
Create Date: 2026-12-07

Excise, LAL reconciliation, costing's litres split, tastings and CCA movements now find a lot's
profile by the workflow output it was made from (``compliance_alcohol_product_profiles.output_id``
= ``inventory_items.source_output_id``), never by product name (wb NAMEID-EXCISE). The column
exists since !790 (``alcohol_product_workflow_001``), which filled it only for some profiles.

This revision:

- adds the partial unique index ``uq_compliance_alcohol_product_org_output`` on
  ``(org_id, output_id) WHERE output_id IS NOT NULL``: one profile per output;
- fills ``output_id`` on a profile that has none **only where exactly one workflow output
  matches**. A profile already linked to a workflow (``process_id``) takes that workflow's final
  output of its name, or the workflow's only final output if stock has no competing identity;
  an unlinked one takes the one output
  of its organisation with its name (a final step's output, or one finished stock already
  carries; trimmed, case-insensitive). Two or more candidates, none, or an output another profile
  already has or also matches: left NULL. Such a profile describes no stock and Customs settings
  asks for its "Workflow – Output". Nothing is guessed;
- clears ``output_id`` where two profiles of one organisation already share it (so the index can
  exist); both then ask for a pick. None are expected: !790 linked by unique name.

Additive and reversible: every row it changes is recorded in ``nameid_excise_backfill`` with its
old values. The downgrade drops the index, puts the old values back on exactly those rows (where
the values are still the ones it wrote), then drops the record table.
"""

from collections import defaultdict
from uuid import UUID

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "nameid_excise_001"
down_revision = "nameid_fifo_backfill_001"
branch_labels = None
depends_on = None

TABLE = "compliance_alcohol_product_profiles"
INDEX = "uq_compliance_alcohol_product_org_output"
RECORD = "nameid_excise_backfill"


def _uuid(value):
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def _key(name):
    return name.strip().casefold() if isinstance(name, str) and name.strip() else None


def _final_outputs(connection, org_id):
    """[(org, process, output_id, name key)] for each workflow's last step's named outputs."""
    rows = connection.execute(
        sa.text("""
            SELECT DISTINCT ON (s.process_id) s.process_id, s.org_id, s.outputs
            FROM steps s
            JOIN processes p ON p.id = s.process_id AND p.org_id = s.org_id
            WHERE CAST(:org_id AS uuid) IS NULL OR s.org_id = CAST(:org_id AS uuid)
            ORDER BY s.process_id, COALESCE(s.position, 0) DESC, COALESCE(s.step_number, 0) DESC
        """),
        {"org_id": org_id},
    )
    out = []
    for process, org, outputs in rows:
        for output in outputs if isinstance(outputs, list) else ():
            if not isinstance(output, dict):
                continue
            output_id, key = _uuid(output.get("id")), _key(output.get("name"))
            if key is not None:
                out.append((org, process, output_id, key))
    return out


def _stock_outputs(connection, org_id):
    """[(org, output_id, name key)] that finished stock (not library stock) carries."""
    rows = connection.execute(
        sa.text("""
            SELECT DISTINCT org_id, source_output_id, name
            FROM inventory_items
            WHERE inventory_type = 'final_product'
              AND source_output_id IS NOT NULL
              AND coalesce(extra_data ->> 'library_stock', 'false') <> 'true'
              AND (CAST(:org_id AS uuid) IS NULL OR org_id = CAST(:org_id AS uuid))
        """),
        {"org_id": org_id},
    )
    return [(org, output_id, _key(name)) for org, output_id, name in rows if _key(name) is not None]


def backfill(connection, org_id=None):
    """Clear shared output ids, then link each unlinked profile with exactly one candidate output.

    Returns the changes made, ``{profile id: (old process, old output, new process, new output)}``.
    """
    profiles = connection.execute(
        sa.text(f"""
            SELECT id, org_id, inventory_name, process_id, output_id
            FROM {TABLE}
            WHERE CAST(:org_id AS uuid) IS NULL OR org_id = CAST(:org_id AS uuid)
        """),
        {"org_id": org_id},
    ).all()
    changes = {}

    # 1. An output two profiles claim is no one's until a person says which.
    holders = defaultdict(list)
    for profile_id, org, _name, process_id, output_id in profiles:
        if output_id is not None:
            holders[(org, output_id)].append((profile_id, process_id))
    for (org, output_id), rows in holders.items():
        if len(rows) == 1:
            continue
        for profile_id, process_id in rows:
            changes[profile_id] = (process_id, output_id, process_id, None)

    # 2. Candidates for each unlinked profile.
    finals = _final_outputs(connection, org_id)
    by_process = defaultdict(list)
    by_name = defaultdict(set)
    declared_by = defaultdict(set)
    for org, process, output_id, key in finals:
        by_process[(org, process)].append((output_id, key))
        by_name[(org, key)].add(output_id)
        if output_id is not None:
            declared_by[(org, output_id)].add(process)
    stock_by_name = defaultdict(set)
    for org, output_id, key in _stock_outputs(connection, org_id):
        by_name[(org, key)].add(output_id)
        stock_by_name[(org, key)].add(output_id)

    claims = defaultdict(list)
    for profile_id, org, name, process_id, output_id in profiles:
        if output_id is not None or profile_id in changes:
            continue
        key = _key(name)
        if process_id is not None:
            outputs = by_process.get((org, process_id), [])
            candidates = {o for o, k in outputs if k == key}
            if not candidates and len(outputs) == 1:
                candidates = {outputs[0][0]}
                if stock_by_name[(org, key)] - candidates:
                    continue
        else:
            candidates = by_name.get((org, key), set()) if key is not None else set()
        if len(candidates) == 1 and None not in candidates:
            claims[(org, next(iter(candidates)))].append((profile_id, process_id))

    for (org, output_id), rows in claims.items():
        if len(rows) != 1 or (org, output_id) in holders:
            continue
        profile_id, process_id = rows[0]
        makers = declared_by.get((org, output_id), set())
        if len(makers) > 1:
            continue
        new_process = process_id if process_id is not None else (next(iter(makers)) if len(makers) == 1 else None)
        changes[profile_id] = (process_id, None, new_process, output_id)

    if changes:
        connection.execute(
            sa.text(f"UPDATE {TABLE} SET process_id = :process, output_id = :output WHERE id = :profile"),
            [{"profile": pid, "process": new[2], "output": new[3]} for pid, new in changes.items()],
        )
    return changes


def upgrade() -> None:
    op.create_table(
        RECORD,
        sa.Column("profile_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organisations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("old_process_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("old_output_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("new_process_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("new_output_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    bind = op.get_bind()
    changes = backfill(bind)
    if changes:
        orgs = dict(bind.execute(sa.text(f"SELECT id, org_id FROM {TABLE}")).all())
        bind.execute(
            sa.text(
                f"INSERT INTO {RECORD} (profile_id, org_id, old_process_id, old_output_id, new_process_id, new_output_id) "
                "VALUES (:profile, :org, :old_process, :old_output, :new_process, :new_output)"
            ),
            [
                {
                    "profile": pid,
                    "org": orgs[pid],
                    "old_process": old_process,
                    "old_output": old_output,
                    "new_process": new_process,
                    "new_output": new_output,
                }
                for pid, (old_process, old_output, new_process, new_output) in changes.items()
            ],
        )
    op.create_index(
        INDEX, TABLE, ["org_id", "output_id"], unique=True, postgresql_where=sa.text("output_id IS NOT NULL")
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    op.execute(
        """
        UPDATE compliance_alcohol_product_profiles p
        SET process_id = r.old_process_id, output_id = r.old_output_id
        FROM nameid_excise_backfill r
        WHERE p.id = r.profile_id
          AND p.org_id = r.org_id
          AND p.output_id IS NOT DISTINCT FROM r.new_output_id
          AND p.process_id IS NOT DISTINCT FROM r.new_process_id
        """
    )
    op.drop_table(RECORD)
