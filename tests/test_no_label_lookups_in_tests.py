"""Tests find the rows they made by id, never by a fixed label across the shared test DB
(AUDIT-NAME-AS-ID, .agents/conventions.md "IDs, not names"; wb TEST-SITE-LENS-NAME-LOOKUP).

The shared test DB keeps rows other tests leaked. `query(InventoryItem).filter(InventoryItem.name ==
"Orris").one()` with no org filter found another test's "Orris" too, raised MultipleResultsFound, and
turned main red (!822). A count of "nothing called X was written" goes red the same way.

This guard flags a lookup in tests/ that filters on a label column against a string literal, with no
org filter in the same query, and ends in `.one()`, `.first()`, `.scalar()`, `.count()`, `[0]` or
the like. Fix one by using the id the API or factory returned; failing that, filter on the test's
own org_id, or give the label a uuid4 suffix. A label built at runtime (an f-string, a variable) is
not judged here: it is usually uuid-suffixed, and a static check can't tell.

Known blind spots (none occur in tests/ today; review catches them): a query built in one statement
and finished in another (`q = ...filter(X.name == "A")` then `q.one()`), and `.in_([...])` /
`.like(...)` / `.ilike(...)` against literals. There is no allowlist: scope the lookup instead.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# Labels two rows can share. `email` is in: a portal principal's email is unique only per (org, customer)
# (!823 fixed three such lookups), and even a globally unique `users.email` literal finds a leaked row
# instead of the test's own. It costs no false positives: every email lookup in tests/ uses a runtime value.
LABELS = frozenset(
    {"name", "title", "label", "sku", "display_name", "inventory_name", "product_name", "biz_e_product_name", "email"}
)
TERMINALS = frozenset({"one", "first", "scalar", "one_or_none", "scalar_one", "scalar_one_or_none", "count", "all"})
ORG_KEYS = ("org_id", "organization_id")


def _calls_in_chain(node: ast.AST) -> list[ast.Call]:
    """Every call on the receiver chain of `node`: `q.filter(a).filter(b).one()` -> [one, filter b, filter a, query]."""
    calls: list[ast.Call] = []
    while True:
        if isinstance(node, ast.Call):
            calls.append(node)
            node = node.func
        elif isinstance(node, ast.Attribute | ast.Subscript):
            node = node.value
        else:
            return calls


def _statement_calls(calls: list[ast.Call]) -> list[ast.Call]:
    """Add the chain inside `session.execute(select(...).where(...))` and `scalars(...)`."""
    extra: list[ast.Call] = []
    for call in calls:
        if isinstance(call.func, ast.Attribute) and call.func.attr in ("execute", "scalars", "scalar") and call.args:
            extra += _calls_in_chain(call.args[0])
    return calls + extra


def _literal_label_filters(call: ast.Call) -> list[str]:
    func = call.func
    if not isinstance(func, ast.Attribute):
        return []
    hits: list[str] = []
    if func.attr in ("filter", "where"):
        for arg in call.args:
            for node in ast.walk(arg):
                if not (isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.Eq)):
                    continue
                sides = [node.left, *node.comparators]
                labels = [s.attr for s in sides if isinstance(s, ast.Attribute) and s.attr in LABELS]
                literal = any(isinstance(s, ast.Constant) and isinstance(s.value, str) for s in sides)
                if labels and literal:
                    hits += labels
    elif func.attr == "filter_by":
        hits += [
            kw.arg
            for kw in call.keywords
            if kw.arg in LABELS and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
        ]
    return hits


def _is_org_column(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr in ORG_KEYS


def _scopes_to_org(arg: ast.AST) -> bool:
    """`X.org_id == v` or `X.org_id.in_(...)`. Not `X.org_id != v`, and not `X.source_org_id == v`."""
    for node in ast.walk(arg):
        if isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.Eq):
            if any(_is_org_column(side) for side in (node.left, *node.comparators)):
                return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "in_":
            if _is_org_column(node.func.value):
                return True
    return False


def _mentions_org(calls: list[ast.Call]) -> bool:
    for call in calls:
        if not (isinstance(call.func, ast.Attribute) and call.func.attr in ("filter", "where", "filter_by")):
            continue
        if any(kw.arg in ORG_KEYS for kw in call.keywords):
            return True
        if any(_scopes_to_org(arg) for arg in call.args):
            return True
    return False


def offenders(source: str, filename: str = "<test>") -> list[str]:
    tree = ast.parse(source, filename)
    found: list[str] = []
    for node in ast.walk(tree):
        end = node
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Call):
            end = node.value  # `.all()[0]`
        if not (isinstance(end, ast.Call) and isinstance(end.func, ast.Attribute) and end.func.attr in TERMINALS):
            continue
        if end.func.attr == "all" and end is node:
            continue  # a bare `.all()` is fine; `.all()[0]` is a lookup
        calls = _statement_calls(_calls_in_chain(end))
        labels = [label for call in calls for label in _literal_label_filters(call)]
        if labels and not _mentions_org(calls):
            found.append(f"{filename}:{end.lineno}: {', '.join(sorted(set(labels)))} == <literal>, no org filter")
    return sorted(set(found))


def test_no_test_looks_up_a_row_by_a_fixed_label_across_orgs():
    found = []
    for path in sorted(TESTS.rglob("*.py")):
        if path.name == Path(__file__).name:
            continue
        found += offenders(path.read_text(), str(path.relative_to(TESTS.parent)))
    assert not found, (
        "These lookups find rows by a fixed label with no org filter, so a leaked row in the shared test "
        "DB with the same label breaks them. Use the id the API or factory returned, or filter on the "
        "test's own org_id:\n" + "\n".join(found)
    )


# The guard itself must go red on the shapes it exists for, and stay quiet on the safe ones.
FLAGGED = [
    'db.query(InventoryItem).filter(InventoryItem.name == "Orris").one()',
    'db.query(InventoryItem).filter(InventoryItem.name == "Huge Item").count()',
    'db.query(Organisation).filter_by(name="Acme").first()',
    'db.query(X).filter(X.sku == "GIN-70").all()[0]',
    'db.execute(select(X).where(X.title == "Recall")).scalar_one()',
    'db.query(X).filter(X.active.is_(True)).filter("Orris" == X.name).one_or_none()',
    # The pre-!823 portal lookups: the email is unique only per (org, customer).
    'db.query(PortalPrincipal).filter_by(email="owner0@brand.test").one()',
    'db.query(User).filter(User.email == "a@b.test").one()',
    # Something org-shaped that doesn't scope the query to the test's org.
    'db.query(X).filter(X.name == "Orris", X.org_id != org.id).one()',
    'db.query(X).filter(X.name == "Orris", X.source_org_id == org.id).one()',
    'db.query(X).filter(X.name == "Orris", X.id == other_org_id).one()',
    'db.query(X).filter(X.name == "Orris").one(org_id=1)',
]
QUIET = [
    'db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.name == "Orris").one()',
    'db.query(X).filter_by(org_id=org.id, name="Orris").one()',
    'db.query(X).filter(X.name == "Orris").filter(X.org_id == org.id).count()',
    'db.query(X).filter(X.org_id.in_(org_ids), X.name == "Orris").count()',
    'db.query(P).filter_by(org_id=org.id, customer_id=c, email="owner0@brand.test").one()',
    "db.query(InventoryItem).filter(InventoryItem.name == name).one()",
    "db.query(InventoryItem).filter(InventoryItem.id == item_id).one()",
    "db.query(User).filter(User.email == account['email']).one()",
    'db.query(X).filter(X.name == "Orris").all()',
]


def test_the_guard_flags_fixed_label_lookups():
    for source in FLAGGED:
        assert offenders(source), source


def test_the_guard_ignores_scoped_or_runtime_labels():
    for source in QUIET:
        assert not offenders(source), source
