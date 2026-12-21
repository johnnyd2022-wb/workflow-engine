"""Delete everything one organisation owns (ACCOUNT-CLOSE). The same walk as ``tests/org_purge.py``,
which the test suite has used to purge its own orgs since finding 4ff460ee; that file explains the
choices. What differs here:

- **One organisation, one transaction**, in the caller's transaction; the caller commits.
- **Hub links from other organisations are expected.** A closed business's Hub presence goes with it:
  other members' comments on its posts, their messages with it, order requests to it. Those rows
  cascade by design (spec AC10). Any *other* row of another organisation pointing at this one's rows
  refuses the erase before the first delete: nothing outside Hub should ever cross tenants.
- **Row counts are taken before deleting**, per table, for the closure record.
"""

from __future__ import annotations

import warnings
from uuid import UUID

from sqlalchemy import MetaData, and_, func, literal, select, text, union_all
from sqlalchemy.exc import IntegrityError, SAWarning

CLOSURE_TABLE = "org_closures"


def live_schema(session) -> MetaData:
    """The database's own tables and keys, reflected now: a table added by a later migration is covered
    without touching this file, and a model a process never imported is not missed."""
    metadata = MetaData()
    metadata.reflect(bind=session.connection())
    return metadata


def _owner(table):
    if table.name == CLOSURE_TABLE:
        return None  # the closure record outlives the organisation
    return table.c.id if table.name == "organisations" else table.c.get("org_id")


def org_row_counts(session, metadata: MetaData, org_id: UUID) -> dict[str, int]:
    """table -> rows the org owns, for every table that holds any."""
    counts = [
        select(literal(table.name), func.count()).select_from(table).where(owner == org_id)
        for table in metadata.tables.values()
        if (owner := _owner(table)) is not None
    ]
    return {name: count for name, count in session.execute(union_all(*counts)) if count}


def foreign_links(session, metadata: MetaData, org_id: UUID) -> dict[str, int]:
    """Rows of other organisations, outside Hub, that point at a row this org owns: link -> count."""
    links, parents = [], {}
    for child in metadata.tables.values():
        if child.name.startswith("hub_"):
            continue
        for key in child.foreign_key_constraints:
            parent = key.referred_table.alias()
            pairs = [(element.parent, parent.c[element.column.name]) for element in key.elements]
            child_owner, parent_owner = _owner(child), _owner(parent.element)
            if child_owner is None or parent_owner is None:
                continue
            parent_owner = parent.c[parent_owner.name]
            if any(mine is child_owner and theirs is parent_owner for mine, theirs in pairs):
                continue  # the key itself keeps both rows in one org
            parents[parent.element.name] = parent.element
            links.append(
                select(literal(f"{child.name}.{'+'.join(c.name for c, _ in pairs)}").label("link"), func.count())
                .select_from(child.join(parent, and_(*(mine == theirs for mine, theirs in pairs))))
                .where(parent_owner == org_id, child_owner != org_id)
            )
    # Locked first, so nobody links a new row to one of these before they go.
    for table in parents.values():
        doomed = select(literal(1)).select_from(table).where(_owner(table) == org_id).with_for_update().subquery()
        # One lock per table, not per row.
        # nosemgrep: sqlalchemy-query-in-for-loop
        session.execute(select(func.count()).select_from(doomed))
    if not links:
        return {}
    return {link: count for link, count in session.execute(union_all(*links)) if count}


def _children_first(metadata: MetaData) -> list:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SAWarning)  # the inventory/receipt cycle: the retry copes
        return list(reversed(metadata.sorted_tables))


def _delete_together(session, tables: list, org_id: UUID) -> None:
    """Tables that hold each other up go in one statement: Postgres checks the keys when it ends."""
    first, *rest = [table.delete().where(table.c.org_id == org_id) for table in tables]
    session.execute(first.add_cte(*[delete.cte(f"erase_{n}") for n, delete in enumerate(rest)]))


def delete_org(session, org_id: UUID) -> dict[str, int]:
    """Delete ``org_id`` and every row it owns. Returns the rows per table. Raises (the caller rolls back)
    when another organisation's non-Hub row points into it, or when anything is left behind.

    The one production path that deletes records the database otherwise protects (customer stock evidence,
    received transfers): ``app.migration_mode`` is set for this transaction alone, which those triggers honour.
    """
    session.execute(text("SET LOCAL lock_timeout = '15s'"))
    session.execute(text("SELECT set_config('app.migration_mode', '1', true)"))
    metadata = live_schema(session)
    if found := foreign_links(session, metadata, org_id):
        raise RuntimeError(f"refusing to erase: rows of another organisation are linked to it: {found}")
    counts = org_row_counts(session, metadata, org_id)
    blocked = [t for t in _children_first(metadata) if "org_id" in t.c and t.name != CLOSURE_TABLE]
    blocked.sort(key=lambda table: not table.name.startswith("hub_"))  # Hub first: its keys cascade
    while blocked:
        postponed = []
        for table in blocked:
            try:
                with session.begin_nested():
                    # One delete per table, not per row.
                    # nosemgrep: sqlalchemy-query-in-for-loop
                    session.execute(table.delete().where(table.c.org_id == org_id))
            except IntegrityError:
                postponed.append(table)
        if len(postponed) == len(blocked):
            _delete_together(session, blocked, org_id)
            break
        blocked = postponed
    organisations = metadata.tables["organisations"]
    session.execute(organisations.delete().where(organisations.c.id == org_id))
    if left := org_row_counts(session, metadata, org_id):
        raise RuntimeError(f"the erase left rows behind: {left}")
    return counts
