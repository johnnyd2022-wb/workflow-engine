"""DAG engine and non-HTTP operations under the central SQL profiler (PERF-SQLPROF-SWEEP, spec sql-sweep AC5).

Every operation runs inside ``sql_profile.operation("dag.<op>[<size>]")``, so its statements, SQL time and wall
time land in one scope per size. Two shapes of workload:

- **graph** (depth x fan-out): a layered DAG built through the same repositories as
  ``tests/dag_traversal_helpers.py``. Layer 0 holds ``fanout`` raw lots; each of ``depth`` steps consumes every lot
  of the layer before it and produces ``fanout`` new ones, so fan-out and fan-in both grow with ``fanout``.
  Operations: execution create, step completion (consumption + outputs), forward / backward traversal, the
  bidirectional trace and the temporal trace.
- **volume** (executions x lots): ``executions`` real two-step batches plus ``lots`` raw lots and ``lots // 10``
  final-product lots of one product. Operations: execution create, ready-step (dependency) resolution, step
  completion, FIFO consumption across every final lot, the three reconciliation paths, stocktake reconcile, sales
  traceability reconcile (invoices without lines), the checks runner, the system-findings cache cold then warm,
  ``prewarm``, event emission, whole-org traversal, and (sweep mode only, it walks every active org) the
  ``warm-system-findings`` CLI through click's runner.

The default size runs in the normal suite, so this module cannot rot; ``SQL_SWEEP_DAG_SIZES=full`` adds the slow
sizes. Each operation must succeed and run at least one statement. With ``SQL_SWEEP_OUT`` set (the sweep does),
the collected profile is written to ``<out>/dag.json`` for ``scripts/sql_sweep.py``.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryType
from app.core.db.models.process import ProcessCategory
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.security.tenant_scope import tenant_scope
from app.observability import sql_profile
from tests.factories import OrganisationFactory, UserFactory

FULL = os.environ.get("SQL_SWEEP_DAG_SIZES") == "full"
SWEEP = os.environ.get("SQL_SWEEP") == "1"

GRAPH_SIZES = [(5, 2)] + ([(5, 8), (20, 2), (20, 8), (80, 2), (80, 8)] if FULL else [])
VOLUME_SIZES = [(10, 100)] + ([(100, 1000), (1000, 5000)] if FULL else [])

OPERATIONS: list[dict] = []


@pytest.fixture(scope="module")
def collected():
    from app.core.db import engine

    with sql_profile.enabled(engine, "full"), sql_profile.collector() as held:
        yield held
        snapshot = held.snapshot()
    out = os.environ.get("SQL_SWEEP_OUT")
    if out:
        path = Path(out) / "dag.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"suite": "dag", "operations": OPERATIONS, "snapshot": snapshot}) + "\n")


class Runner:
    """Runs named operations in profiler scopes and records the outcome for the report."""

    def __init__(self, db, org_id, size: str) -> None:
        self.db, self.org_id, self.size = db, org_id, size
        self.scopes: list[str] = []

    def __call__(self, op: str, entry: str, fn: Callable, *, note: str = "", kind: str = "dag", tenant: bool = True):
        scope = f"{op}[{self.size}]"
        record = {"op": op, "size": self.size, "scope": scope, "entry": entry, "note": note, "ok": False}
        OPERATIONS.append(record)
        try:
            with sql_profile.operation(scope, kind=kind):
                if tenant:
                    with tenant_scope(self.org_id):
                        result = fn()
                else:
                    result = fn()
            record["ok"] = True
        except Exception as exc:
            self.db.rollback()
            record["error"] = f"{type(exc).__name__}: {exc}"[:300]
            raise
        self.scopes.append(scope)
        return result


def _assert_profiled(held, scopes: list[str]) -> None:
    seen = held.snapshot()["scopes"]
    empty = [scope for scope in scopes if seen.get(scope, {}).get("calls", 0) < 1]
    assert not empty, f"operations that ran no SQL in their profiler scope: {empty}"


# --------------------------------------------------------------------------------------
# Builders (same repositories as tests/dag_traversal_helpers.py)
# --------------------------------------------------------------------------------------


def _new_org(db):
    org = OrganisationFactory()
    db.commit()
    user = UserFactory(org_id=org.id, email=f"sweep-{uuid.uuid4().hex[:10]}@example.test")
    db.commit()
    return org.id, user.id, user.email


def _layered_process(db, org_id, depth: int, fanout: int):
    repo = ProcessRepository(db)
    process = repo.create_process(
        org_id=org_id,
        name=f"Sweep layered d{depth} f{fanout}",
        description="",
        category=ProcessCategory.MANUFACTURING,
        is_draft=False,
    )
    for layer in range(1, depth + 1):
        repo.add_step(
            process_id=process.id,
            org_id=org_id,
            step_number=layer,
            position=layer * 1000,
            name=f"Layer{layer}",
            inputs=[{"name": f"L{layer - 1}_{j}", "quantity": 1, "unit": "kg"} for j in range(fanout)],
            outputs=[{"name": f"L{layer}_{j}", "quantity": 1, "unit": "kg"} for j in range(fanout)],
        )
    return process


# --------------------------------------------------------------------------------------
# Graph shape: depth x fan-out
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("depth", "fanout"), GRAPH_SIZES, ids=[f"d{d}-f{f}" for d, f in GRAPH_SIZES])
def test_graph_operations_are_profiled(db, collected, depth, fanout):
    from app.features.traceability.dagtraversal import DAGTracer, trace_bidirectional
    from app.features.traceability.temporal_dag_tracer import TemporalDAGTracer

    org_id, _, _ = _new_org(db)
    run = Runner(db, org_id, f"depth={depth},fanout={fanout}")
    inv, execs = InventoryRepository(db), ExecutionRepository(db)
    process = _layered_process(db, org_id, depth, fanout)
    layer = [
        inv.create_inventory_item(
            org_id=org_id, name=f"L0_{j}", quantity="1", unit="kg", inventory_type=InventoryType.RAW_MATERIAL.value
        )
        for j in range(fanout)
    ]
    first_ids = [item.id for item in layer]
    execution = run(
        "dag.execution_create",
        "ExecutionRepository.create_execution",
        lambda: execs.create_execution(org_id=org_id, process_id=process.id),
        note="one execution; steps = depth",
    )
    steps = (
        db.query(ExecutionStep)
        .filter(ExecutionStep.execution_id == execution.id)
        .order_by(ExecutionStep.step_number)
        .all()
    )
    for number, step in enumerate(steps, start=1):
        inputs = [{"name": item.name, "quantity": 1, "unit": "kg", "inventory_item_id": str(item.id)} for item in layer]
        outputs = [{"name": f"L{number}_{j}", "quantity": 1, "unit": "kg"} for j in range(fanout)]
        run(
            "dag.complete_step",
            "ExecutionRepository.complete_step",
            lambda step=step, inputs=inputs, outputs=outputs: execs.complete_step(
                execution_step_id=step.id, org_id=org_id, actual_inputs=inputs, actual_outputs=outputs
            ),
            note=f"consumes {fanout} lots, declares {fanout} outputs; scopes_seen = depth",
        )
        kind = InventoryType.FINAL_PRODUCT.value if number == depth else InventoryType.WORK_IN_PROGRESS.value
        layer = [
            inv.create_inventory_item(
                org_id=org_id,
                name=f"L{number}_{j}",
                quantity="1",
                unit="kg",
                inventory_type=kind,
                source_execution_id=execution.id,
                source_execution_step_id=step.id,
                source_step_name=f"Layer{number}",
            )
            for j in range(fanout)
        ]
    last_ids = [item.id for item in layer]

    run(
        "dag.traverse_forward",
        "DAGTracer.traverse(direction=forward)",
        lambda: DAGTracer(org_id=org_id, session=db).traverse(first_ids, "forward", include_quantity_filter=False),
        note="from every layer-0 lot",
    )
    run(
        "dag.traverse_backward",
        "DAGTracer.traverse(direction=backward)",
        lambda: DAGTracer(org_id=org_id, session=db).traverse(last_ids, "backward", include_quantity_filter=False),
        note="from every last-layer lot",
    )
    run(
        "dag.trace_bidirectional",
        "dagtraversal.trace_bidirectional",
        lambda: trace_bidirectional(org_id, db, layer[0].id, include_quantity_filter=False),
        note="what /api/core/inventory/trace runs",
    )
    run(
        "dag.temporal_trace",
        "TemporalDAGTracer.trace",
        lambda: TemporalDAGTracer(db, org_id, as_of=datetime.now(UTC), max_depth=10).trace(last_ids[0]),
        note="event-sourced, max_depth 10",
    )
    _assert_profiled(collected, run.scopes)


# --------------------------------------------------------------------------------------
# Volume: executions x lots
# --------------------------------------------------------------------------------------


def _two_step_process(db, org_id, gin_output):
    repo = ProcessRepository(db)
    process = repo.create_process(
        org_id=org_id,
        name="Sweep volume process",
        description="",
        category=ProcessCategory.MANUFACTURING,
        is_draft=False,
    )
    step1 = repo.add_step(
        process_id=process.id,
        org_id=org_id,
        step_number=1,
        position=1000,
        name="Macerate",
        inputs=[{"name": "Botanical", "quantity": 1, "unit": "kg"}],
        outputs=[{"name": "Wash", "quantity": 1, "unit": "kg"}],
    )
    step2 = repo.add_step(
        process_id=process.id,
        org_id=org_id,
        step_number=2,
        position=2000,
        name="Bottle",
        inputs=[{"name": "Wash", "quantity": 1, "unit": "kg"}],
        outputs=[{"id": str(gin_output), "name": "Sweep Gin", "quantity": 1, "unit": "bottle"}],
    )
    return process, step1, step2


def _seed_invoices(db, org_id, count: int) -> None:
    rows = [
        {
            "id": uuid.uuid4(),
            "org": org_id,
            "xid": uuid.uuid4().hex,
            "tid": "sweep-tenant",
            "num": f"SW-{i}",
            "total": Decimal("115.00"),
            "d": date.today() - timedelta(days=i % 300),
        }
        for i in range(count)
    ]
    db.execute(
        text(
            "INSERT INTO xero_invoices (id, org_id, xero_invoice_id, xero_tenant_id, invoice_number, invoice_type, "
            "status, sub_total, total_tax, total, amount_due, amount_paid, currency_code, date, due_date, created_at, "
            "updated_at) VALUES (:id, :org, :xid, :tid, :num, 'ACCREC', 'PAID', 100, 15, :total, 0, :total, 'NZD', "
            ":d, :d, now(), now())"
        ),
        rows,
    )
    db.commit()


@pytest.mark.parametrize(("executions", "lots"), VOLUME_SIZES, ids=[f"e{e}-l{n}" for e, n in VOLUME_SIZES])
def test_volume_operations_are_profiled(db, collected, executions, lots):
    from app.core.utils.emit_event import emit_event
    from app.features.compliance_checks import system_findings_cache as sfc
    from app.features.compliance_checks.routes.corechecks import CoreChecksRunner
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
    from app.features.inventory import stocktake
    from app.features.reconciliation import service as reconciliation
    from app.features.traceability.dagtraversal import DAGTracer

    org_id, user_id, email = _new_org(db)
    run = Runner(db, org_id, f"executions={executions},lots={lots}")
    inv, execs = InventoryRepository(db), ExecutionRepository(db)
    gin_output = uuid.uuid4()  # the finished product's identity: sales draw by it (NAMEID-FIFO)
    process, step1, step2 = _two_step_process(db, org_id, gin_output)
    finals = max(lots // 10, 1)
    with tenant_scope(org_id):
        for i in range(lots):
            inv.create_inventory_item(
                org_id=org_id,
                name="Botanical",
                quantity="1000",
                unit="kg",
                inventory_type=InventoryType.RAW_MATERIAL.value,
                expiry_date=date.today() + timedelta(days=30 + i % 400),
                commit=False,
            )
        for i in range(finals):
            inv.create_inventory_item(
                org_id=org_id,
                name="Sweep Gin",
                quantity="1",
                unit="bottle",
                inventory_type=InventoryType.FINAL_PRODUCT.value,
                source_output_id=gin_output,
                extra_data={"batch_number": i + 1},
                commit=False,
            )
        db.commit()
        botanical = inv.create_inventory_item(
            org_id=org_id,
            name="Botanical",
            quantity=str(executions * 2 + 10),
            unit="kg",
            inventory_type=InventoryType.RAW_MATERIAL.value,
        )
    botanical_id = botanical.id

    last = None
    for _ in range(executions):
        execution = run(
            "dag.execution_create",
            "ExecutionRepository.create_execution",
            lambda: execs.create_execution(org_id=org_id, process_id=process.id),
        )
        ready = run(
            "dag.ready_steps",
            "ExecutionRepository.get_ready_steps",
            lambda execution=execution: execs.get_ready_steps(execution.id, org_id),
            note="dependency resolution",
        )
        run(
            "dag.complete_step",
            "ExecutionRepository.complete_step",
            lambda ready=ready: execs.complete_step(
                execution_step_id=ready[0].id,
                org_id=org_id,
                actual_inputs=[
                    {"name": "Botanical", "quantity": 1, "unit": "kg", "inventory_item_id": str(botanical_id)}
                ],
                actual_outputs=[{"name": "Wash", "quantity": 1, "unit": "kg"}],
            ),
            note="consumes one lot; scopes_seen = executions",
        )
        last = execution
    last_id = last.id
    last_step = (
        db.query(ExecutionStep)
        .filter(ExecutionStep.execution_id == last_id)
        .order_by(ExecutionStep.step_number)
        .first()
    )
    last_step_id = last_step.id
    _seed_invoices(db, org_id, max(executions, 10))

    run(
        "dag.fifo_consume",
        "InventoryRepository.consume_final_product_fifo",
        lambda: inv.consume_final_product_fifo(org_id=org_id, source_output_id=gin_output, quantity=str(finals)),
        note=f"drains all {finals} final lots in one call",
    )

    def untracked(name, qty="5"):
        with tenant_scope(org_id):
            return inv.create_inventory_item(
                org_id=org_id,
                name=name,
                quantity=qty,
                unit="kg",
                inventory_type=InventoryType.RAW_MATERIAL.value,
                extra_data={"untracked": True},
            ).id

    add_id, exec_id, reduce_id = untracked("Sweep Untracked A"), untracked("Sweep Untracked B"), untracked("Wash")
    run(
        "dag.reconcile_via_addition",
        "reconciliation.service.reconcile_via_addition",
        lambda: reconciliation.reconcile_via_addition(
            org_id, db, str(user_id), email, "Sweep Untracked A", "5", "kg", InventoryType.RAW_MATERIAL.value, add_id
        ),
    )
    run(
        "dag.reconcile_via_execution",
        "reconciliation.service.reconcile_via_execution",
        lambda: reconciliation.reconcile_via_execution(
            org_id, db, str(user_id), email, exec_id, process.id, step1.id, "Wash", "5", "kg"
        ),
    )
    run(
        "dag.reconcile_reduce_only",
        "reconciliation.service.reconcile_output_to_untracked_reduce_only",
        lambda: reconciliation.reconcile_output_to_untracked_reduce_only(
            org_id, db, str(user_id), email, reduce_id, Decimal("1"), "kg", "Wash", last_id, last_step_id
        ),
    )

    def stocktake_reconcile():
        started = stocktake.start_stocktake(db, org_id, date.today(), "scheduled", None, user_id)
        db.commit()
        return stocktake.reconcile(db, org_id, started)

    run("dag.stocktake_reconcile", "inventory.stocktake.reconcile", stocktake_reconcile, note="start + reconcile")
    run(
        "dag.sales_reconcile",
        "SalesTraceabilityService.reconcile_org",
        lambda: SalesTraceabilityService(db).reconcile_org(org_id),
        note="synced invoices without line items",
    )
    run(
        "dag.checks_run_all",
        "CoreChecksRunner.run_all_checks",
        lambda: CoreChecksRunner(org_id, db).run_all_checks(),
        note="readiness, expiry and validation checks",
    )

    def cold():
        db.execute(text("DELETE FROM system_findings_cache WHERE org_id = :o"), {"o": org_id})
        db.commit()
        return sfc.get_or_compute(org_id, db)

    run("dag.system_findings.cold", "system_findings_cache.get_or_compute", cold, note="cache row deleted first")
    run(
        "dag.system_findings.warm",
        "system_findings_cache.get_or_compute",
        lambda: sfc.get_or_compute(org_id, db),
        note="straight after the cold call",
    )
    run("dag.system_findings.prewarm", "system_findings_cache.prewarm", lambda: sfc.prewarm(org_id, db))
    run(
        "dag.emit_event",
        "core.utils.emit_event",
        lambda: emit_event("inventory_item.updated", "inventory_item", botanical_id, {"name": "Botanical"}, org_id),
        note="separate session, fire-and-forget",
    )
    run(
        "dag.traverse_org",
        "DAGTracer.traverse(direction=forward)",
        lambda: DAGTracer(org_id=org_id, session=db).traverse([botanical_id], "forward", include_quantity_filter=False),
        note="loads the whole org's step/item graph",
    )
    if SWEEP:
        from click.testing import CliRunner

        from app.cli.maintenance import warm_system_findings

        def cli():
            result = CliRunner().invoke(warm_system_findings, catch_exceptions=False)
            assert result.exit_code == 0, result.output

        run(
            "op.cli.warm_system_findings",
            "workflow warm-system-findings",
            cli,
            kind="op",
            tenant=False,
            note="every active org in the private DB",
        )
    _assert_profiled(collected, run.scopes)
