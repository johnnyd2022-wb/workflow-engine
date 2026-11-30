"""scripts/cache_graph.py: the CI cache dependency graph (spec .agents/specs/be-cache.md, AC6).

Each fixture is a tiny repo written to tmp_path with the same layout the analyser reads (app/, a
migration listing trigger-covered tables, app/core/cache/graph_lock.json). The scenarios are the brief's:
a new transitive read, an uncovered writer, an unresolved call, recursion, a nested cache, plus dynamic
SQL, fingerprint drift and the merge-target diff. The last test runs it on this repo.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import cache_graph  # noqa: E402

MODELS = """
class Base: ...

class Item(Base):
    __tablename__ = "items"

class Order(Base):
    __tablename__ = "orders"

class Reservation(Base):
    __tablename__ = "reservations"
"""

CACHE_PKG = """
def cached(name, *, depends_on, version=1, ttl_seconds=None):
    def deco(fn):
        return fn
    return deco
"""


def make_repo(tmp_path: Path, files: dict[str, str], covered=("items",), lock=True) -> Path:
    root = tmp_path / "repo"
    base = {
        "app/__init__.py": "",
        "app/core/__init__.py": "",
        "app/core/cache/__init__.py": CACHE_PKG,
        "app/models.py": MODELS,
        "app/core/db/migrations/versions/gen_001.py": f"CACHE_GENERATION_TABLES_ADDED = {tuple(covered)!r}\n",
    }
    for rel, text in {**base, **files}.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text), encoding="utf-8")
    if lock:
        cache_graph.write_lock(root, cache_graph.analyse(root))
    return root


def problems(root: Path, name: str) -> list[dict]:
    return cache_graph.analyse(root)["caches"][name]["problems"]


def kinds(root: Path, name: str) -> set[str]:
    return {p["kind"] for p in problems(root, name)}


COVERED = {
    "app/stock.py": """
        from app.core.cache import cached
        from app.models import Item

        def _available(session, org_id):
            return session.query(Item).filter(Item.org_id == org_id).count()

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            return {"available": _available(session, org_id)}
    """,
    "app/writes.py": """
        from app.models import Item

        def add_item(session, org_id):
            session.add(Item(org_id=org_id))
    """,
}


def test_a_covered_root_passes_and_reports_its_chain_and_writers(tmp_path):
    root = make_repo(tmp_path, COVERED)
    c = cache_graph.analyse(root)["caches"]["inventory_summary"]
    assert c["problems"] == []
    assert c["inferred_reads"]["items"]["chains"] == ["inventory_summary -> _available -> items"]
    assert c["writers"]["items"] == [
        {"function": "add_item", "line": 5, "op": "INSERT (constructor)", "path": "app/writes.py"}
    ]
    assert c["invalidation"] == {"items": "generation triggers"}


def test_a_new_transitive_read_and_its_uncovered_writer_fail_with_the_exact_chain(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Item
        from app.orders import reserved_orders

        def available_stock(session, org_id):
            return session.query(Item).count() - reserved_orders(session, org_id)

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            return available_stock(session, org_id)
    """
    files["app/orders.py"] = """
        from app.models import Order

        def reserved_orders(session, org_id):
            return session.query(Order).filter(Order.status == "reserved").count()

        def cancel_order(session, order_id):
            session.query(Order).filter(Order.id == order_id).update({"status": "cancelled"})
    """
    root = make_repo(tmp_path, files)
    probs = problems(root, "inventory_summary")
    missing = [p for p in probs if p["kind"] == "missing-dependency"]
    assert missing and missing[0]["message"] == "Missing declared dependency: orders"
    assert missing[0]["chains"] == ["inventory_summary -> available_stock -> reserved_orders -> orders"]
    uncovered = [p["message"] for p in probs if p["kind"] == "uncovered-writer"]
    assert "Uncovered writer: cancel_order -> UPDATE (query) orders" in uncovered
    assert cache_graph.main(["--root", str(root)]) == 1


def test_an_undeclared_read_fails_even_when_its_table_already_has_triggers(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] += """
        from app.models import Order

        def extra(session):
            return session.query(Order).count()
    """
    files["app/stock.py"] = files["app/stock.py"].replace(
        'return {"available": _available(session, org_id)}',
        'return {"available": _available(session, org_id), "o": extra(session)}',
    )
    root = make_repo(tmp_path, files, covered=("items", "orders"))  # orders is covered, just not declared
    assert [p["message"] for p in problems(root, "inventory_summary")] == ["Missing declared dependency: orders"]


def test_a_query_held_in_a_variable_is_found_as_a_writer(tmp_path):
    files = dict(COVERED)
    files["app/orders.py"] = """
        from app.models import Order

        def close_old(session, org_id):
            q = session.query(Order).filter(Order.org_id == org_id)
            q = q.filter(Order.status == "open")
            return q.update({"status": "closed"})
    """
    files["app/stock.py"] = files["app/stock.py"].replace('depends_on=("items",)', 'depends_on=("items", "orders")')
    files["app/stock.py"] += """
        from app.models import Order

        def extra(session):
            return session.query(Order).count()
    """
    files["app/stock.py"] = files["app/stock.py"].replace(
        'return {"available": _available(session, org_id)}',
        'return {"available": _available(session, org_id), "o": extra(session)}',
    )
    root = make_repo(tmp_path, files, covered=("items", "orders"))
    c = cache_graph.analyse(root)["caches"]["inventory_summary"]
    assert {"function": "close_old", "op": "UPDATE (query)", "path": "app/orders.py", "line": 7} in c["writers"][
        "orders"
    ]


def test_declaring_and_covering_the_new_read_makes_it_pass(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = files["app/stock.py"].replace('depends_on=("items",)', 'depends_on=("items", "orders")')
    files["app/stock.py"] += """
        from app.models import Order

        def extra(session):
            return session.query(Order).count()
    """
    files["app/stock.py"] = files["app/stock.py"].replace(
        'return {"available": _available(session, org_id)}',
        'return {"available": _available(session, org_id), "o": extra(session)}',
    )
    # Declared but not trigger-covered: still a failure, naming the missing invalidation.
    uncovered = make_repo(tmp_path, files, covered=("items",))
    assert kinds(uncovered, "inventory_summary") == {"uncovered-writer"}
    assert [p["message"] for p in problems(uncovered, "inventory_summary")] == [
        "Uncovered writer: (no writer found statically) -> ? orders"
    ]
    root = make_repo(tmp_path / "b", files, covered=("items", "orders"))
    assert problems(root, "inventory_summary") == []


def test_an_unresolved_call_fails_until_it_is_reviewed(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Item

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id, *, loader=None):
            handler = getattr(session, "custom_" + str(org_id))
            return handler() + session.query(Item).count()
    """
    root = make_repo(tmp_path, files)
    probs = problems(root, "inventory_summary")
    unresolved = [p for p in probs if p["kind"] == "unresolved"]
    assert {p["message"] for p in unresolved} == {
        "Unresolved: reflection: getattr(...) @ inventory_summary",
        "Unresolved: dynamic-call: handler(...) (a value, not a known function) @ inventory_summary",
    }
    assert unresolved[0]["sites"][0].startswith("app/stock.py:")
    lock_path = root / cache_graph.LOCK_REL
    lock = json.loads(lock_path.read_text())
    for p in unresolved:
        bid = p["message"].removeprefix("Unresolved: ")
        lock["caches"]["inventory_summary"]["reviewed"][bid] = "reviewed: reads nothing"  # a bare string
    lock_path.write_text(json.dumps(lock))
    assert {p["kind"] for p in problems(root, "inventory_summary")} == {"review-format"}  # must name targets
    for bid in lock["caches"]["inventory_summary"]["reviewed"]:
        lock["caches"]["inventory_summary"]["reviewed"][bid] = {"reason": "reads nothing", "targets": []}
    lock_path.write_text(json.dumps(lock))
    # ...and the call sites it covers (review M1 of MR !782).
    missing_calls = [p for p in problems(root, "inventory_summary") if p["kind"] == "review-format"]
    assert len(missing_calls) == 2 and all("does not name its call sites" in p["message"] for p in missing_calls)
    calls = {p["message"].split(": ", 1)[1]: p["calls"] for p in missing_calls}
    assert calls == {
        "reflection: getattr(...) @ inventory_summary": ["getattr(session, 'custom_' + str(org_id))"],
        "dynamic-call: handler(...) (a value, not a known function) @ inventory_summary": ["handler()"],
    }
    for bid, sites in calls.items():
        lock["caches"]["inventory_summary"]["reviewed"][bid]["calls"] = sites
    lock_path.write_text(json.dumps(lock))
    assert problems(root, "inventory_summary") == []


def test_a_reviewed_boundarys_targets_are_traversed_and_fingerprinted(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Item

        class Total:
            def add(self, n):
                self.n = n + 1

        class Repo:
            def __init__(self, session):
                self.session = session

            def add(self, n):  # a data-touching .add elsewhere makes the dispatch unresolved
                return self.session.query(Item).count()

        def make():
            return Total()

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            make().add(1)
            return session.query(Item).count()
    """
    root = make_repo(tmp_path, files)
    (bid,) = [p["message"].removeprefix("Unresolved: ") for p in problems(root, "inventory_summary")]
    lock_path = root / cache_graph.LOCK_REL
    lock = json.loads(lock_path.read_text())
    lock["caches"]["inventory_summary"]["reviewed"][bid] = {
        "reason": "a Total",
        "targets": ["app.stock:Total.add"],
        "calls": ["make().add(1)"],
    }
    lock_path.write_text(json.dumps(lock))
    c = cache_graph.analyse(root)["caches"]["inventory_summary"]
    assert "Total.add" in c["functions"]  # traversed
    cache_graph.write_lock(root, cache_graph.analyse(root))
    assert problems(root, "inventory_summary") == []
    p = root / "app/stock.py"
    p.write_text(p.read_text().replace("self.n = n + 1", "self.n = n + 2"))  # a change inside the target
    assert [x["kind"] for x in problems(root, "inventory_summary")] == ["fingerprint-drift"]
    lock = json.loads(lock_path.read_text())
    lock["caches"]["inventory_summary"]["reviewed"][bid]["targets"] = ["app.stock:Nope.add"]
    lock_path.write_text(json.dumps(lock))
    assert "Reviewed target does not exist: app.stock:Nope.add" in {
        x["message"] for x in problems(root, "inventory_summary")
    }


MASKED = {
    "app/stock.py": """
        from app.core.cache import cached
        from app.models import Item, Order

        class OrderRepo:
            def __init__(self, session):
                self.session = session

            def get(self, org_id):  # a data-touching .get makes every .get on an unknown receiver unresolved
                return self.session.query(Order).filter(Order.org_id == org_id).first()

        def summarise(d):
            return d["name"].get("after", "?"), d["status"].get("after", "?")

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id, diff):
            return summarise(diff), session.query(Item).count()
    """,
}
MASKED_BID = "dispatch: .get(...) on an unknown receiver; app candidates that touch data: OrderRepo.get @ summarise"


def _review_masked(root: Path) -> Path:
    lock_path = root / cache_graph.LOCK_REL
    lock = json.loads(lock_path.read_text())
    lock["caches"]["inventory_summary"]["reviewed"][MASKED_BID] = {
        "reason": "the receivers are values inside an event's JSON diff; dict.get reads no data",
        "targets": [],
        "calls": ["d['name'].get('after', '?')", "d['status'].get('after', '?')"],
    }
    lock_path.write_text(json.dumps(lock))
    return lock_path


@pytest.mark.parametrize(
    "new_call",
    [
        # the reviewer's mutation (MR !782 M1): a repository reached through a dict, same method name
        'repos = {"s": OrderRepo(d)}\n    _flag = repos["s"].get(1)',
        # a second call with exactly the text of a reviewed one is still a new site
        'd["name"].get("after", "?")',
    ],
)
def test_a_review_covers_its_call_sites_not_every_later_call_of_the_same_kind(tmp_path, new_call):
    root = make_repo(tmp_path, MASKED)
    _review_masked(root)
    assert problems(root, "inventory_summary") == []
    p = root / "app/stock.py"
    p.write_text(p.read_text().replace("def summarise(d):\n", f"def summarise(d):\n    {new_call}\n"))
    # The documented "review, then --write" step refreshes the fingerprint but never edits a review, so the
    # new site must keep the run red.
    assert cache_graph.main(["--root", str(root), "--write"]) == 1
    probs = problems(root, "inventory_summary")
    changed = [x for x in probs if x["kind"] == "review-sites-changed"]
    assert len(changed) == 1 and changed[0]["message"].startswith(f"Reviewed call sites changed: {MASKED_BID}; new: ")
    assert cache_graph.main(["--root", str(root)]) == 1
    # Reviewing the new site (adding it to "calls") is what turns it green again.
    lock_path = root / cache_graph.LOCK_REL
    lock = json.loads(lock_path.read_text())
    lock["caches"]["inventory_summary"]["reviewed"][MASKED_BID]["calls"] = changed[0]["calls"]
    lock_path.write_text(json.dumps(lock))
    assert [x["kind"] for x in problems(root, "inventory_summary") if x["kind"] != "unresolved"] == []


def test_a_removed_call_site_also_needs_the_review_updated(tmp_path):
    root = make_repo(tmp_path, MASKED)
    _review_masked(root)
    p = root / "app/stock.py"
    p.write_text(p.read_text().replace(', d["status"].get("after", "?")', ""))
    cache_graph.write_lock(root, cache_graph.analyse(root))
    (changed,) = [x for x in problems(root, "inventory_summary") if x["kind"] == "review-sites-changed"]
    assert changed["message"].endswith("; gone: d['status'].get('after', '?')")


def test_the_reviewers_masked_get_in_home_activity_fails_after_write(tmp_path):
    """MR !782 M1 on the real tree: a new SettingsRepository(...).get in _dashboard_event_log_period, then --write."""
    root = tmp_path / "repo"
    for d in cache_graph.SCAN_DIRS:
        if (REPO / d).is_dir():
            shutil.copytree(
                REPO / d,
                root / d,
                ignore=lambda _dir, names: [
                    n for n in names if not n.endswith((".py", ".json")) and "." in n or n == "__pycache__"
                ],
            )
    rel = "app/features/dashboard/routes/dashboard_routes.py"
    src = (root / rel).read_text()
    assert src.count("    raw_total = q.count()\n") == 1
    (root / rel).write_text(
        src.replace(
            "    raw_total = q.count()\n",
            "    raw_total = q.count()\n"
            '    repos = {"s": SettingsRepository(session)}\n'
            '    _flag = repos["s"].get(org_id)\n',
        )
    )
    assert cache_graph.main(["--root", str(root), "--write"]) == 1
    c = cache_graph.analyse(root)["caches"]["home_activity"]
    assert any(
        p["kind"] == "review-sites-changed"
        and "@ _dashboard_event_log_period" in p["message"]
        and p["message"].endswith("new: repos['s'].get(org_id)")
        for p in c["problems"]
    ), c["problems"]


def test_recursion_terminates_and_still_finds_reads_inside_the_cycle(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Item, Reservation

        def walk(session, node):
            if node:
                return visit(session, node - 1)
            return session.query(Item).count()

        def visit(session, node):
            session.query(Reservation).count()
            return walk(session, node)

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            return walk(session, 3)
    """
    root = make_repo(tmp_path, files)
    c = cache_graph.analyse(root)["caches"]["inventory_summary"]
    assert c["cycles"] == ["walk -> ... -> visit -> walk"]
    assert c["inferred_reads"]["reservations"]["chains"] == ["inventory_summary -> walk -> visit -> reservations"]
    assert {p["message"] for p in c["problems"] if p["kind"] == "missing-dependency"} == {
        "Missing declared dependency: reservations"
    }


def test_a_nested_cache_is_refused(tmp_path):
    files = dict(COVERED)
    files["app/inner.py"] = """
        from app.core.cache import cached
        from app.models import Item

        @cached("inner", depends_on=("items",))
        def inner(session, org_id):
            return session.query(Item).count()
    """
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.inner import inner

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            return inner(session, org_id)
    """
    root = make_repo(tmp_path, files)
    msgs = [p["message"] for p in problems(root, "inventory_summary")]
    assert "Nested cache: inventory_summary reaches inner" in msgs


@pytest.mark.parametrize(
    "call,nested", [("inner.for_request(session, org_id)", True), ("inner.uncached(session, org_id)", False)]
)
def test_for_request_is_a_nested_cache_and_uncached_is_traversed(tmp_path, call, nested):
    files = dict(COVERED)
    files["app/inner.py"] = """
        from app.core.cache import cached
        from app.models import Order

        @cached("inner", depends_on=("orders",))
        def inner(session, org_id):
            return session.query(Order).count()
    """
    files["app/stock.py"] = f"""
        from app.core.cache import cached
        from app.inner import inner

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            return {call}
    """
    root = make_repo(tmp_path, files, covered=("items", "orders"))
    msgs = {p["message"] for p in problems(root, "inventory_summary")}
    assert ("Nested cache: inventory_summary reaches inner" in msgs) is nested
    assert "Missing declared dependency: orders" in msgs  # either way its reads are this root's reads


def test_tuple_unpacking_from_an_annotated_return_keeps_builtin_types(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Item

        class Repo:
            def __init__(self, session):
                self.session = session

            def get(self, x):  # a data-touching .get elsewhere in the app
                return self.session.query(Item).get(x)

        def counts(session) -> tuple[dict, list[dict]]:
            return {"n": session.query(Item).count()}, []

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            by_name, rows = counts(session)
            return by_name.get("n"), rows.copy()
    """
    root = make_repo(tmp_path, files)
    assert problems(root, "inventory_summary") == []  # dict.get, not a possible Repo.get
    files["app/stock.py"] = files["app/stock.py"].replace("-> tuple[dict, list[dict]]", "")
    root = make_repo(tmp_path / "b", files)
    assert any("dispatch: .get(" in p["message"] for p in problems(root, "inventory_summary"))


@pytest.mark.parametrize(
    "annotation,used,expect_unresolved",
    [
        ("-> tuple[dict, Repo]", "rows", True),  # rows is a Repo: its .get reads data
        ("-> tuple[dict, Repo]", "by_name", False),  # by_name is the dict: position matters
        ("-> tuple[Repo, dict]", "by_name", True),
        ("-> tuple[Repo, dict]", "rows", False),
        ("-> list[dict]", "by_name", True),  # not a tuple: element types are not known
        ("-> tuple[dict, dict]", "rows", False),
    ],
)
def test_tuple_unpacking_types_each_element_by_position(tmp_path, annotation, used, expect_unresolved):
    files = dict(COVERED)
    files["app/stock.py"] = f"""
        from app.core.cache import cached
        from app.models import Item, Order

        class Repo:
            def __init__(self, session):
                self.session = session

            def get(self, x):
                return self.session.query(Order).get(x)

        def counts(session) {annotation}:
            return {{"n": 1}}, Repo(session)

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            by_name, rows = counts(session)
            session.query(Item).count()
            return {used}.get("n"), by_name, rows
    """
    root = make_repo(tmp_path, files, covered=("items", "orders"))
    msgs = [p["message"] for p in problems(root, "inventory_summary")]
    flagged = any("dispatch: .get(" in m for m in msgs)
    # A Repo-typed element resolves to Repo.get and its read of orders shows up as a missing dependency.
    missing_orders = "Missing declared dependency: orders" in msgs
    assert (flagged or missing_orders) is expect_unresolved, msgs


@pytest.mark.parametrize("update_triggers", [False, True])
def test_a_sequence_token_table_needs_update_triggers_for_its_non_insert_writers(tmp_path, update_triggers):
    files = dict(COVERED)
    files["app/core/cache/generations.py"] = (
        'SEQUENCE_TOKEN_TABLES = ("orders",)\nSEQUENCE_TOKEN_INSERTERS = {"orders": ("app/orders.py:add",)}\n'
    )
    if update_triggers:
        files["app/core/db/migrations/versions/gen_002.py"] = (
            'CACHE_GENERATION_UPDATE_DELETE_TABLES_ADDED = ("orders",)\n'
        )
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Order

        @cached("inventory_summary", depends_on=("orders",))
        def inventory_summary(session, org_id):
            return session.query(Order).count()
    """
    files["app/orders.py"] = """
        from sqlalchemy import text
        from app.models import Order

        def add(session, org_id):
            session.add(Order(org_id=org_id))

        def backdate(session):
            session.execute(text("UPDATE orders SET created_at = now()"))
    """
    root = make_repo(tmp_path, files, covered=())
    c = cache_graph.analyse(root)["caches"]["inventory_summary"]
    msgs = [p["message"] for p in c["problems"]]
    expected = (
        []
        if update_triggers
        else ["Uncovered writer: backdate -> UPDATE (raw SQL) orders (its sequence token covers inserts only)"]
    )
    assert msgs == expected  # the INSERT writer is covered by the sequence either way
    assert c["invalidation"]["orders"] == (
        "sequence token + update/delete triggers" if update_triggers else "sequence token (inserts only)"
    )


def test_a_sequence_token_table_refuses_an_unlisted_inserter(tmp_path):
    """MR !782 review L4: raw SQL that picks its own seq (a gap) inserts without moving the token."""
    files = dict(COVERED)
    files["app/core/cache/generations.py"] = (
        'SEQUENCE_TOKEN_TABLES = ("orders",)\nSEQUENCE_TOKEN_INSERTERS = {"orders": ("app/orders.py:add",)}\n'
    )
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Order

        @cached("inventory_summary", depends_on=("orders",))
        def inventory_summary(session, org_id):
            return session.query(Order).count()
    """
    files["app/orders.py"] = """
        from app.models import Order

        def add(session, org_id):
            session.add(Order(org_id=org_id))
    """
    files["scripts/backfill.py"] = """
        from sqlalchemy import text

        def backfill(session):
            session.execute(text("INSERT INTO orders (org_id, seq) VALUES (:o, 7)"))
    """
    root = make_repo(tmp_path, files, covered=())
    assert [p["message"] for p in problems(root, "inventory_summary")] == [
        "Unlisted inserter: backfill -> INSERT (raw SQL) orders (its sequence token is right only if seq comes "
        "from the per-org allocator)"
    ]
    gen = root / "app/core/cache/generations.py"
    gen.write_text(
        gen.read_text().replace('("app/orders.py:add",)', '("app/orders.py:add", "scripts/backfill.py:backfill")')
    )
    assert problems(root, "inventory_summary") == []


def test_probe_analyses_an_uncached_function_without_failing_or_locking(tmp_path):
    files = dict(COVERED)
    files["app/orders.py"] = """
        from app.models import Order

        def heavy(session):
            return session.query(Order).count()
    """
    root = make_repo(tmp_path, files)
    result = cache_graph.analyse(root, ("app.orders:heavy",))
    probe = result["caches"]["probe:heavy"]
    assert sorted(probe["inferred_reads"]) == ["orders"] and probe["problems"]  # reported...
    assert cache_graph.main(["--root", str(root), "--probe", "app.orders:heavy"]) == 0  # ...never fatal
    cache_graph.main(["--root", str(root), "--probe", "app.orders:heavy", "--write"])
    assert "probe:heavy" not in json.loads((root / cache_graph.LOCK_REL).read_text())["caches"]  # never locked
    with pytest.raises(SystemExit):
        cache_graph.analyse(root, ("app.orders:missing",))


def test_raw_sql_is_read_and_dynamic_sql_is_unresolved(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from sqlalchemy import text
        from app.core.cache import cached

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id, *, table="items"):
            a = session.execute(text("SELECT count(*) FROM items i JOIN orders o ON o.item_id = i.id")).scalar()
            b = session.execute(text(f"SELECT count(*) FROM {table}")).scalar()
            return a + b
    """
    files["app/purge.py"] = """
        from sqlalchemy import text

        def purge(session):
            session.execute(text("DELETE FROM orders WHERE created_at < now() - interval '1 year'"))
    """
    root = make_repo(tmp_path, files)
    probs = problems(root, "inventory_summary")
    assert "Missing declared dependency: orders" in {p["message"] for p in probs}
    assert "Uncovered writer: purge -> DELETE (raw SQL) orders" in {p["message"] for p in probs}
    assert any(p["kind"] == "unresolved" and "dynamic-sql" in p["message"] for p in probs)


def test_clock_and_config_reads_inside_a_root_must_be_reviewed(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from datetime import date
        from app.core.cache import cached
        from app.models import Item

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            return session.query(Item).filter(Item.expiry < date.today()).count()
    """
    root = make_repo(tmp_path, files)
    assert {p["message"] for p in problems(root, "inventory_summary")} == {
        "Unresolved: clock: date.today() @ inventory_summary"
    }


def test_a_method_call_on_an_unknown_value_resolves_only_when_every_candidate_is_data_free(tmp_path):
    files = dict(COVERED)
    files["app/stock.py"] = """
        from app.core.cache import cached
        from app.models import Item

        class Total:
            def as_dict(self):
                return {"n": 1}

        def make():
            return Total()

        @cached("inventory_summary", depends_on=("items",))
        def inventory_summary(session, org_id):
            return make().as_dict(), session.query(Item).count()
    """
    root = make_repo(tmp_path, files)
    assert problems(root, "inventory_summary") == []  # as_dict's only candidate is pure
    files["app/other.py"] = """
        from app.models import Order

        class OrderRepo:
            def __init__(self, session):
                self.session = session

            def as_dict(self):
                return self.session.query(Order).all()
    """
    root = make_repo(tmp_path / "b", files)
    msgs = {p["message"] for p in problems(root, "inventory_summary")}
    assert any(m.startswith("Unresolved: dispatch: .as_dict(...)") and "OrderRepo.as_dict" in m for m in msgs)


def test_changed_code_needs_a_fingerprint_refresh(tmp_path):
    root = make_repo(tmp_path, COVERED)
    assert problems(root, "inventory_summary") == []
    p = root / "app/stock.py"
    p.write_text(p.read_text().replace(".count()", ".limit(5).count()"))
    assert [x["kind"] for x in problems(root, "inventory_summary")] == ["fingerprint-drift"]
    assert cache_graph.main(["--root", str(root), "--write"]) == 0
    assert problems(root, "inventory_summary") == []
    # A docstring or comment is not code: no refresh needed.
    p.write_text(
        p.read_text().replace("def _available(session, org_id):", 'def _available(session, org_id):\n    """Count."""')
    )
    assert problems(root, "inventory_summary") == []


def test_comparison_with_the_merge_target_reports_new_reads_writers_and_chains(tmp_path):
    root = make_repo(tmp_path, COVERED, covered=("items", "orders"))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", "base"], cwd=root, check=True
    )
    stock = root / "app/stock.py"
    stock.write_text(
        stock.read_text()
        .replace('depends_on=("items",)', 'depends_on=("items", "orders")')
        .replace("from app.models import Item", "from app.models import Item, Order")
        .replace(
            'return {"available": _available(session, org_id)}',
            'return {"a": _available(session, org_id), "o": session.query(Order).count()}',
        )
    )
    (root / "app/writes.py").write_text(
        (root / "app/writes.py").read_text() + "\ndef drop(session):\n    session.query(Order).delete()\n"
    )
    (root / "app/writes.py").write_text(
        (root / "app/writes.py")
        .read_text()
        .replace("from app.models import Item", "from app.models import Item, Order")
    )
    cache_graph.write_lock(root, cache_graph.analyse(root))
    out = tmp_path / "g.json"
    assert cache_graph.main(["--root", str(root), "--base", "HEAD", "--json", str(out)]) == 0
    changes = json.loads(out.read_text())["changes"]["inventory_summary"]
    assert changes["new_reads"] == ["orders"]
    assert changes["new_chains"] == ["inventory_summary -> orders"]
    assert changes["new_writers"] == ["orders: drop DELETE (query)"]
    assert changes["changed_functions"] == ["inventory_summary"]


def test_output_is_deterministic(tmp_path):
    root = make_repo(tmp_path, COVERED)
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    cache_graph.main(["--root", str(root), "--json", str(a)])
    cache_graph.main(["--root", str(root), "--json", str(b)])
    assert a.read_bytes() == b.read_bytes()


# ------------------------------------------------------------------------------------------------
# the real repo
# ------------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def real():
    return cache_graph.analyse(REPO)


def test_every_cached_root_in_this_repo_passes(real):
    assert real["caches"], "no @cached roots found: the analyser is not seeing app/"
    for name, c in real["caches"].items():
        assert c["problems"] == [], (name, c["problems"])
        covered = {"generation triggers", "sequence token + update/delete triggers"}
        assert set(c["invalidation"]) == set(c["declared"]), name
        assert set(c["invalidation"].values()) <= covered, (name, c["invalidation"])


def test_the_sales_dependencies_are_inferred_by_traversal_not_copied(real):
    c = real["caches"]["home_sales_figures"]
    assert sorted(c["inferred_reads"]) == ["costing_settings", "xero_credit_notes", "xero_invoices"]
    assert any("base_currency -> costing_settings" in ch for ch in c["inferred_reads"]["costing_settings"]["chains"])
    assert len(c["functions"]) >= 5


def test_the_analyser_and_the_runtime_registry_agree_on_every_cache(real):
    import importlib

    from app.core.cache import REGISTRY

    for c in real["caches"].values():  # import each root's module so its decorator registers
        importlib.import_module(c["path"].removesuffix(".py").replace("/", "."))
    app_caches = {n: s for n, s in REGISTRY.items() if not s.module.startswith("tests.")}
    assert sorted(app_caches) == sorted(real["caches"])
    for name, spec in app_caches.items():
        assert sorted(spec.depends_on) == real["caches"][name]["declared"], name


def test_every_lock_fingerprint_is_the_one_the_runtime_keys_by(real):
    from app.core.cache import readthrough

    readthrough.reset_settings()
    for name, c in real["caches"].items():
        assert readthrough.fingerprint(name) == c["fingerprint"][:12], name
