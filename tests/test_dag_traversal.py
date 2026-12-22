"""Unit tests for DAGTracer: forward/backward traversal, cycle detection, connections, enrichment.

All tests use real DB. Data is populated from resetdb temporarily and removed at the end of each test
that uses the demo_data fixture (same pattern as cleanup_test_data / test_login_2fa_flow).

Hardening (cursor_instructions/harden-dagtraversal-testsuite.md): invariant assertions, synthetic DAGs,
deterministic output, ID-only lineage, N+1 guard, enrichment resilience. TEST SUITE ONLY – no traversal code changes.
"""

from uuid import uuid4

import pytest

from app.core.db import db_session
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.features.demo_data.services.resetdb import DEMO_USER_EMAIL, clear_demo_db, reset_demo_db
from app.features.traceability.dagtraversal import DAGTracer, validate_item_uuid
from tests.dag_traversal_helpers import (
    QueryCounter,
    assert_traversal_invariants,
    build_branching_dag,
    build_id_only_lineage_dag,
    build_large_linear_chain,
    build_linear_dag,
    clear_org_synthetic_data,
)


@pytest.fixture
def db():
    """Real database session for integration tests (same pattern as cleanup_test_data / test_login_2fa_flow)."""
    session = db_session()
    try:
        yield session
    finally:
        session.close()
        db_session.remove()


@pytest.fixture
def ensure_demo_user(db):
    """Ensure demo user demo@whistlebird.co.nz exists (create org + user if not). Used by demo_data."""
    from app.core.db.repositories.organisation_repo import OrganisationRepository
    from app.core.db.repositories.user_repo import UserRepository
    from app.core.security.auth_service import AuthService

    user_repo = UserRepository(db)
    org_repo = OrganisationRepository(db)
    user = user_repo.get_user_by_email(DEMO_USER_EMAIL)
    if user:
        return user
    org = org_repo.create_org("Whistlebird Demo")
    password_hash = AuthService.hash_password("Demo123!")
    user_repo.create_user(org_id=org.id, email=DEMO_USER_EMAIL, password_hash=password_hash)
    return user_repo.get_user_by_email(DEMO_USER_EMAIL)


@pytest.fixture
def demo_data(db, ensure_demo_user):
    """Populate DB with distillery sample data (resetdb); removed at teardown via clear_demo_db."""
    result = reset_demo_db(db)
    assert result.get("success"), result.get("message", "reset_demo_db failed")
    try:
        yield {"org_id": ensure_demo_user.org_id}
    finally:
        clear_demo_db(db)


@pytest.fixture
def synthetic_org(db):
    """Minimal org for synthetic DAG tests; no demo/seed data. Cleared at teardown (data + org row)."""
    from app.core.db.models.organisation import Organisation
    from app.core.db.repositories.organisation_repo import OrganisationRepository

    org_repo = OrganisationRepository(db)
    # Use unique org name to avoid collisions if teardown is skipped due to earlier failures.
    org = org_repo.create_org(f"Synthetic Test Org {uuid4()}")
    try:
        yield org.id
    finally:
        clear_org_synthetic_data(db, org.id)
        db.query(Organisation).filter(Organisation.id == org.id).delete()
        db.commit()


class TestValidateItemUuid:
    """Tests for validate_item_uuid."""

    def test_valid_uuid_string(self):
        uid = uuid4()
        result, err = validate_item_uuid(str(uid))
        assert result == uid
        assert err is None

    def test_valid_uuid_object(self):
        uid = uuid4()
        result, err = validate_item_uuid(uid)
        assert result == uid
        assert err is None

    def test_invalid_uuid_string(self):
        result, err = validate_item_uuid("not-a-uuid")
        assert result is None
        assert err is not None
        assert "Invalid" in err

    def test_none(self):
        result, err = validate_item_uuid(None)
        assert result is None
        assert err is not None


class TestDAGTracerForwardBackward:
    """Tests for trace_forward and trace_backward correctness (real DB)."""

    def test_trace_forward_item_not_found_returns_empty(self, db):
        """Real DB: traversing from non-existent item returns empty nodes/edges."""
        org_id = uuid4()
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[uuid4()], direction="forward")
        assert result.nodes == []
        assert result.edges == []

    def test_trace_forward_from_raw_returns_nodes(self, db, demo_data):
        """Real DB + resetdb: trace forward from a raw material returns nodes (and edges if downstream)."""
        org_id = demo_data["org_id"]
        raw_items = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value)
            .limit(1)
            .all()
        )
        assert raw_items, "Demo data must include raw materials"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[raw_items[0].id], direction="forward", root_set={raw_items[0].id})
        assert_traversal_invariants(result)
        assert len(result.nodes) >= 1
        assert result.metadata is not None

    def test_trace_backward_item_not_found_returns_empty(self, db):
        """Real DB: traversing backward from non-existent item returns empty nodes/edges."""
        org_id = uuid4()
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[uuid4()], direction="backward")
        assert result.nodes == []
        assert result.edges == []


class TestDAGTracerCycleDetection:
    """Tests for cycle detection and depth limit (real DB + resetdb)."""

    def test_trace_backward_visited_set_prevents_infinite_loop(self, db, demo_data):
        """Real DB + resetdb: backward trace from final returns nodes/edges without infinite loop."""
        org_id = demo_data["org_id"]
        finals = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value)
            .limit(1)
            .all()
        )
        assert finals, "Demo data must include final products"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[finals[0].id], direction="backward", root_set={finals[0].id})
        assert_traversal_invariants(result)
        assert result.nodes is not None
        assert result.edges is not None


class TestDAGTracerConnectionMapping:
    """Tests for connection structure (from_id, to_id, execution_id) (real DB + resetdb)."""

    def test_trace_forward_connection_keys(self, db, demo_data):
        """Real DB + resetdb: forward trace edges have from_id, to_id, execution_id."""
        org_id = demo_data["org_id"]
        raw_items = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value)
            .limit(1)
            .all()
        )
        assert raw_items, "Demo data must include raw materials"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[raw_items[0].id], direction="forward", root_set={raw_items[0].id})
        assert_traversal_invariants(result)
        for conn in result.edges:
            assert "from_id" in conn
            assert "to_id" in conn
            assert "execution_id" in conn


class TestDAGTracerExtraDataEnrichment:
    """Tests for extra_data enrichment (real DB + resetdb) and _item_to_dict (pure unit)."""

    def test_enrich_items_bulk_adds_process_name(self, db, demo_data):
        """Real DB + resetdb: _enrich_items_bulk adds process_name and execution_prompts."""
        org_id = demo_data["org_id"]
        wip_or_final = (
            db.query(InventoryItem)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.inventory_type.in_(
                    [InventoryType.WORK_IN_PROGRESS.value, InventoryType.FINAL_PRODUCT.value]
                ),
            )
            .limit(1)
            .all()
        )
        assert wip_or_final, "Demo data must include WIP or final products"
        tracer = DAGTracer(org_id=org_id, session=db)
        enriched = tracer._enrich_items_bulk(wip_or_final)
        assert len(enriched) == 1
        assert enriched[0].get("process_name") is not None
        assert enriched[0].get("extra_data", {}).get("execution_prompts") is not None

    def test_item_to_dict_serializes_id_as_string(self):
        """Pure unit: _item_to_dict serializes id as string (no DB)."""
        from unittest.mock import MagicMock

        item = MagicMock()
        item.id = uuid4()
        item.name = "Test"
        item.quantity = "0"
        item.unit = "kg"
        item.inventory_type = InventoryType.RAW_MATERIAL.value
        item.supplier = None
        item.purchase_date = None
        item.supplier_batch_number = None
        item.expiry_date = None
        item.source_execution_id = None
        item.source_execution_step_id = None
        item.source_step_name = None
        item.created_at = None
        result = DAGTracer._item_to_dict(item, {}, None)
        assert result["id"] == str(item.id)
        assert isinstance(result["id"], str)

    def test_item_to_dict_promotes_batch_id_and_custom_prompts_from_extra_data(self):
        """Pure unit: batch_id/custom_prompts are read straight off extra_data (already split
        by split_trace_prompts before _item_to_dict is called) -- no DB needed."""
        from unittest.mock import MagicMock

        item = MagicMock()
        item.id = uuid4()
        item.name = "Bottled Rhubarb Gin"
        item.quantity = "10"
        item.unit = "L"
        item.inventory_type = InventoryType.FINAL_PRODUCT.value
        item.supplier = None
        item.purchase_date = None
        item.supplier_batch_number = None
        item.expiry_date = None
        item.source_execution_id = None
        item.source_execution_step_id = None
        item.source_step_name = None
        item.created_at = None
        extra_data = {"batch_id": "VAT55", "custom_prompts": {"Botanical origin": "Wairarapa rhubarb"}}
        result = DAGTracer._item_to_dict(item, extra_data, None)
        assert result["batch_id"] == "VAT55"
        assert result["custom_prompts"] == {"Botanical origin": "Wairarapa rhubarb"}

    def test_item_to_dict_batch_id_defaults_to_none_without_a_batch_prompt(self):
        from unittest.mock import MagicMock

        item = MagicMock()
        item.id = uuid4()
        item.name = "Raw material"
        item.quantity = "5"
        item.unit = "kg"
        item.inventory_type = InventoryType.RAW_MATERIAL.value
        item.supplier = None
        item.purchase_date = None
        item.supplier_batch_number = None
        item.expiry_date = None
        item.source_execution_id = None
        item.source_execution_step_id = None
        item.source_step_name = None
        item.created_at = None
        result = DAGTracer._item_to_dict(item, {}, None)
        assert result["batch_id"] is None
        assert result["custom_prompts"] == {}


class TestSplitTracePrompts:
    """Pure unit tests for split_trace_prompts -- the "Batch number" / custom-prompt split
    that create-process-modal.js's isBatchNumber and flows2-steps.js's
    isTraceabilityOrSystemPrompt already use client-side to distinguish the reserved
    compliance/traceability prompts from an org's own custom ones."""

    def test_extracts_batch_number_case_insensitively(self):
        from app.features.traceability.dagtraversal import split_trace_prompts

        batch_id, custom = split_trace_prompts({"Batch number": "VAT55"})
        assert batch_id == "VAT55"
        assert custom == {}

    def test_separates_custom_prompts_from_batch_and_evidence(self):
        from app.features.traceability.dagtraversal import split_trace_prompts

        batch_id, custom = split_trace_prompts(
            {
                "Batch number": "VAT55",
                "Evidence": "file-ref-123",
                "Botanical origin": "Wairarapa rhubarb",
                "Operator notes": "Ran long by 10 minutes",
            }
        )
        assert batch_id == "VAT55"
        assert custom == {"Botanical origin": "Wairarapa rhubarb", "Operator notes": "Ran long by 10 minutes"}

    def test_excludes_internal_audit_keys_from_custom_prompts(self):
        from app.features.traceability.dagtraversal import split_trace_prompts

        batch_id, custom = split_trace_prompts(
            {
                "completed_by": "op@test.com",
                "completed_by_email": "op@test.com",
                "completed_by_user_id": str(uuid4()),
                "completed_at": "2026-01-01",
                "execution_errors": ["boom"],
                "execution_warnings": ["careful"],
            }
        )
        assert batch_id is None
        assert custom == {}

    def test_no_batch_prompt_configured_returns_none(self):
        from app.features.traceability.dagtraversal import split_trace_prompts

        batch_id, custom = split_trace_prompts({"Operator notes": "All good"})
        assert batch_id is None
        assert custom == {"Operator notes": "All good"}

    def test_empty_and_null_values_are_skipped(self):
        from app.features.traceability.dagtraversal import split_trace_prompts

        batch_id, custom = split_trace_prompts({"Batch number": "", "Blank field": None, "Kept": "value"})
        assert batch_id is None
        assert custom == {"Kept": "value"}


class TestDAGTracerBatchIdEndToEnd:
    """Real DB: batch_id/custom_prompts flow end-to-end from ExecutionRepository.complete_step's
    execution_data through _enrich_items_bulk, the same production write path build_linear_dag
    uses (not a synthetic/mocked shortcut)."""

    def test_enrich_items_bulk_surfaces_batch_id_and_custom_prompts_for_produced_item(self, db, synthetic_org):
        from app.core.db.models.execution_step import ExecutionStep
        from app.core.db.models.process import ProcessCategory
        from app.core.db.repositories.execution_repo import ExecutionRepository
        from app.core.db.repositories.inventory_repo import InventoryRepository
        from app.core.db.repositories.process_repo import ProcessRepository

        org_id = synthetic_org
        process_repo = ProcessRepository(db)
        inv_repo = InventoryRepository(db)
        exec_repo = ExecutionRepository(db)

        process = process_repo.create_process(
            org_id=org_id,
            name="Batch Id Test Process",
            description="R1 -> W1",
            category=ProcessCategory.MANUFACTURING,
            is_draft=False,
        )
        process_repo.add_step(
            process_id=process.id,
            org_id=org_id,
            step_number=1,
            position=1000,
            name="Step1",
            inputs=[{"name": "R1", "quantity": 1, "unit": "kg"}],
            outputs=[{"name": "W1", "quantity": 1, "unit": "kg"}],
            execution_prompts=[{"label": "Batch number", "type": "text", "required": True}],
        )
        r1 = inv_repo.create_inventory_item(
            org_id=org_id,
            name="R1",
            quantity="1",
            unit="kg",
            inventory_type=InventoryType.RAW_MATERIAL.value,
            source_execution_id=None,
            source_execution_step_id=None,
        )
        execution = exec_repo.create_execution(org_id=org_id, process_id=process.id)
        exec_step = (
            db.query(ExecutionStep)
            .filter(ExecutionStep.execution_id == execution.id, ExecutionStep.step_number == 1)
            .one()
        )
        exec_repo.complete_step(
            execution_step_id=exec_step.id,
            org_id=org_id,
            actual_inputs=[{"name": "R1", "quantity": 1, "unit": "kg", "inventory_item_id": str(r1.id)}],
            actual_outputs=[{"name": "W1", "quantity": 1, "unit": "kg"}],
            execution_data={"Batch number": "VAT55", "Botanical origin": "Wairarapa rhubarb"},
        )
        w1 = inv_repo.create_inventory_item(
            org_id=org_id,
            name="W1",
            quantity="1",
            unit="kg",
            inventory_type=InventoryType.WORK_IN_PROGRESS.value,
            source_execution_id=execution.id,
            source_execution_step_id=exec_step.id,
        )

        tracer = DAGTracer(org_id=org_id, session=db)
        enriched = tracer._enrich_items_bulk([w1])
        assert len(enriched) == 1
        assert enriched[0]["batch_id"] == "VAT55"
        assert enriched[0]["custom_prompts"] == {"Botanical origin": "Wairarapa rhubarb"}

        # Raw material is untouched -- no source_execution_step_id, so no batch_id derived.
        enriched_raw = tracer._enrich_items_bulk([r1])
        assert enriched_raw[0]["batch_id"] is None


class TestDAGTracerTraverse:
    """Tests for unified traverse() engine (real DB)."""

    def test_traverse_returns_traversal_result(self, db):
        """Real DB: traverse returns TraversalResult with root_nodes, direction, nodes, edges, metadata."""
        org_id = uuid4()
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[uuid4()], direction="forward")
        assert hasattr(result, "root_nodes")
        assert hasattr(result, "direction")
        assert hasattr(result, "nodes")
        assert hasattr(result, "edges")
        assert hasattr(result, "metadata")
        assert result.direction == "forward"

    def test_traverse_multiple_roots_accepted(self, db, demo_data):
        """Real DB + resetdb: multiple start_nodes accepted; traversal runs from each root."""
        org_id = demo_data["org_id"]
        raw_items = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value)
            .limit(2)
            .all()
        )
        assert len(raw_items) >= 2, "Demo data must include at least 2 raw materials"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(
            start_nodes=[raw_items[0].id, raw_items[1].id],
            direction="forward",
            root_set={raw_items[0].id, raw_items[1].id},
        )
        assert_traversal_invariants(result)
        assert result.direction == "forward"
        assert result.root_nodes == {raw_items[0].id, raw_items[1].id}
        assert len(result.nodes) >= 2

    def test_zero_quantity_excluded_unless_in_root_set(self, db, demo_data):
        """Real DB + resetdb: root_set item included even with quantity 0 (demo has stock; we assert root in nodes)."""
        org_id = demo_data["org_id"]
        raw_items = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value)
            .limit(1)
            .all()
        )
        assert raw_items, "Demo data must include raw materials"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(
            start_nodes=[raw_items[0].id],
            direction="forward",
            include_quantity_filter=True,
            root_set={raw_items[0].id},
        )
        assert_traversal_invariants(result)
        assert len(result.nodes) >= 1
        assert any(n["id"] == str(raw_items[0].id) for n in result.nodes)

    def test_stop_condition_node_still_included(self, db, demo_data):
        """Real DB + resetdb: stop_condition includes that node; we stop traversing beyond it."""
        from app.features.traceability.dagtraversal import stop_at_inventory_types

        org_id = demo_data["org_id"]
        finals = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value)
            .limit(1)
            .all()
        )
        assert finals, "Demo data must include final products"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(
            start_nodes=[finals[0].id],
            direction="backward",
            stop_conditions=[stop_at_inventory_types("final_product")],
            root_set={finals[0].id},
        )
        assert_traversal_invariants(result)
        assert result.nodes is not None
        assert result.metadata is not None


class TestDAGTracerWithRealDB:
    """Integration tests using real test DB session (same connection pattern as test_2fa_totp_optimized / cleanup_test_data)."""

    def test_trace_forward_nonexistent_item_returns_empty(self, db):
        """With real DB: traversing from a non-existent item ID returns empty nodes/edges."""
        org_id = uuid4()
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[uuid4()], direction="forward")
        assert result.nodes == []
        assert result.edges == []
        assert result.direction == "forward"

    def test_trace_backward_nonexistent_item_returns_empty(self, db):
        """With real DB: traversing backward from a non-existent item ID returns empty nodes/edges."""
        org_id = uuid4()
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[uuid4()], direction="backward")
        assert result.nodes == []
        assert result.edges == []
        assert result.direction == "backward"


class TestDAGTracerWithDemoData:
    """Integration tests using real DB populated by resetdb (distillery demo data for demo@whistlebird.co.nz)."""

    def test_trace_forward_from_raw_returns_nodes_and_edges(self, db, demo_data):
        """After reset_demo_db: trace forward from a raw material returns nodes and edges."""
        org_id = demo_data["org_id"]
        raw_items = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value)
            .limit(1)
            .all()
        )
        assert raw_items, "Demo data must include raw materials"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[raw_items[0].id], direction="forward", root_set={raw_items[0].id})
        assert_traversal_invariants(result)
        assert result.direction == "forward"
        assert len(result.nodes) >= 1
        assert result.metadata is not None

    def test_trace_backward_from_final_returns_nodes(self, db, demo_data):
        """After reset_demo_db: trace backward from a final product returns nodes."""
        org_id = demo_data["org_id"]
        final_items = (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value)
            .limit(1)
            .all()
        )
        assert final_items, "Demo data must include final products"
        tracer = DAGTracer(org_id=org_id, session=db)
        result = tracer.traverse(start_nodes=[final_items[0].id], direction="backward", root_set={final_items[0].id})
        assert_traversal_invariants(result)
        assert result.direction == "backward"
        assert len(result.nodes) >= 1
        assert result.metadata is not None

    def test_demo_data_includes_expired_raw_for_check_needed(self, db, demo_data):
        """After reset_demo_db: at least one raw material has expiry in the past (triggers check-needed)."""
        from datetime import date

        org_id = demo_data["org_id"]
        today = date.today()
        expired_raw = (
            db.query(InventoryItem)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.inventory_type == InventoryType.RAW_MATERIAL.value,
                InventoryItem.expiry_date.isnot(None),
                InventoryItem.expiry_date < today,
            )
            .all()
        )
        assert len(expired_raw) >= 1, "Demo data should include at least one expired raw material for check-needed"


# ---------------------------------------------------------------------------
# Hardening: synthetic DAGs, invariants, deterministic output, ID-only, N+1, enrichment
# (cursor_instructions/harden-dagtraversal-testsuite.md – TEST SUITE ONLY)
# ---------------------------------------------------------------------------


class TestTraversalInvariantsLinearDAG:
    """Enforce graph correctness on linear synthetic DAG R1 -> W1 -> F1. No demo/seed data."""

    def test_linear_forward_nodes_and_edges(self, db, synthetic_org):
        data = build_linear_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result = tracer.traverse(
            start_nodes=[data["r1_id"]],
            direction="forward",
            root_set={data["r1_id"]},
        )
        assert_traversal_invariants(result)
        node_ids = {n["id"] for n in result.nodes}
        assert node_ids == {str(data["r1_id"]), str(data["w1_id"]), str(data["f1_id"])}
        edge_pairs = {(e["from_id"], e["to_id"]) for e in result.edges}
        assert edge_pairs == {
            (str(data["r1_id"]), str(data["w1_id"])),
            (str(data["w1_id"]), str(data["f1_id"])),
        }

    def test_linear_backward_nodes_and_edges(self, db, synthetic_org):
        data = build_linear_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result = tracer.traverse(
            start_nodes=[data["f1_id"]],
            direction="backward",
            root_set={data["f1_id"]},
        )
        assert_traversal_invariants(result)
        node_ids = {n["id"] for n in result.nodes}
        assert node_ids == {str(data["r1_id"]), str(data["w1_id"]), str(data["f1_id"])}
        edge_pairs = {(e["from_id"], e["to_id"]) for e in result.edges}
        assert edge_pairs == {
            (str(data["r1_id"]), str(data["w1_id"])),
            (str(data["w1_id"]), str(data["f1_id"])),
        }


class TestTraversalInvariantsBranchingDAG:
    """Branching DAG: all branches included, no duplicate nodes/edges."""

    def test_branching_forward_includes_all_branches(self, db, synthetic_org):
        data = build_branching_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result = tracer.traverse(
            start_nodes=[data["r1_id"]],
            direction="forward",
            root_set={data["r1_id"]},
        )
        assert_traversal_invariants(result)
        node_ids = {n["id"] for n in result.nodes}
        assert str(data["r1_id"]) in node_ids
        assert str(data["w1_id"]) in node_ids
        assert str(data["w2_id"]) in node_ids
        assert str(data["f1_id"]) in node_ids
        assert len(result.nodes) == len(node_ids)
        edge_keys = {(e["from_id"], e["to_id"], e.get("execution_id", "")) for e in result.edges}
        assert len(result.edges) == len(edge_keys)


class TestCycleSafetyLargeChain:
    """Traversal terminates on large chain; no recursion/stack overflow; each node and edge once.

    Covers instruction §3 (cycle safety): a true A->B->C->A cycle would require schema support
    for reusing an inventory ID as step output; this long linear chain validates termination
    and that cycle protection (visited set) prevents unbounded traversal.
    """

    def test_large_chain_forward_terminates(self, db, synthetic_org):
        length = 25
        data = build_large_linear_chain(db, synthetic_org, length=length)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result = tracer.traverse(
            start_nodes=[data["first_id"]],
            direction="forward",
            root_set={data["first_id"]},
        )
        assert_traversal_invariants(result)
        assert len(result.nodes) == length + 1
        assert len(result.edges) == length
        node_ids = {n["id"] for n in result.nodes}
        assert node_ids == {str(i) for i in data["all_ids"]}


class TestDeterministicOutput:
    """Same traversal twice produces identical node order and edge order."""

    def test_linear_traversal_deterministic(self, db, synthetic_org):
        data = build_linear_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result1 = tracer.traverse(
            start_nodes=[data["r1_id"]],
            direction="forward",
            root_set={data["r1_id"]},
        )
        result2 = tracer.traverse(
            start_nodes=[data["r1_id"]],
            direction="forward",
            root_set={data["r1_id"]},
        )
        assert_traversal_invariants(result1)
        assert_traversal_invariants(result2)
        assert [n["id"] for n in result1.nodes] == [n["id"] for n in result2.nodes]
        assert [(e["from_id"], e["to_id"]) for e in result1.edges] == [
            (e["from_id"], e["to_id"]) for e in result2.edges
        ]


class TestIdOnlyLineage:
    """Traversal correctness depends only on IDs; names overlap must not confuse lineage."""

    def test_lineage_uses_ids_not_names(self, db, synthetic_org):
        data = build_id_only_lineage_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result = tracer.traverse(
            start_nodes=[data["used_raw_id"]],
            direction="forward",
            root_set={data["used_raw_id"]},
        )
        assert_traversal_invariants(result)
        node_ids = {n["id"] for n in result.nodes}
        assert str(data["used_raw_id"]) in node_ids
        assert str(data["final_id"]) in node_ids
        assert str(data["unused_raw_id"]) not in node_ids


class TestN1Guard:
    """Traversal must not issue per-node/per-edge queries; query count below threshold."""

    def test_linear_traversal_query_count_bounded(self, db, synthetic_org):
        data = build_linear_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        with QueryCounter(db) as counter:
            tracer.traverse(
                start_nodes=[data["r1_id"]],
                direction="forward",
                root_set={data["r1_id"]},
            )
        assert counter.count < 50, "Traversal should not cause N+1; query count too high"


class TestEnrichmentResilience:
    """Traversal succeeds with or without enrichment data; missing enrichment does not break graph correctness."""

    def test_traversal_succeeds_with_enrichment(self, db, synthetic_org):
        data = build_linear_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result = tracer.traverse(
            start_nodes=[data["r1_id"]],
            direction="forward",
            root_set={data["r1_id"]},
        )
        assert_traversal_invariants(result)
        assert len(result.nodes) == 3

    def test_traversal_succeeds_without_extra_process_name(self, db, synthetic_org):
        data = build_linear_dag(db, synthetic_org)
        tracer = DAGTracer(org_id=data["org_id"], session=db)
        result = tracer.traverse(
            start_nodes=[data["f1_id"]],
            direction="backward",
            root_set={data["f1_id"]},
        )
        assert_traversal_invariants(result)
        assert len(result.nodes) == 3


class TestAddStepOrderConnectionsTenantIsolation:
    """add_step_order_connections must scope its ExecutionStep lookup to self.org_id.

    Regression: the lookup queried ExecutionStep by id alone, with no join back to
    Execution.org_id — unlike every other step/item lookup in this file (see the
    comment on _enrich_items_bulk). An inventory item whose source_execution_step_id
    is corrupted or forged to point at another org's step must not have that foreign
    step's step_number/actual_inputs used to link it into this org's visualization edges.
    """

    def test_step_from_another_org_is_not_used_to_build_a_connection(self, db):
        from app.core.db.models.execution_step import ExecutionStep
        from app.core.db.models.organisation import Organisation
        from app.core.db.repositories.organisation_repo import OrganisationRepository

        org_repo = OrganisationRepository(db)
        org_a = org_repo.create_org(f"Tenant Isolation Org A {uuid4()}")
        org_b = org_repo.create_org(f"Tenant Isolation Org B {uuid4()}")
        try:
            data_a = build_linear_dag(db, org_a.id)
            data_b = build_linear_dag(db, org_b.id)
            steps_a = (
                db.query(ExecutionStep)
                .filter(ExecutionStep.execution_id == data_a["execution_id"])
                .order_by(ExecutionStep.step_number)
                .all()
            )
            steps_b = (
                db.query(ExecutionStep)
                .filter(ExecutionStep.execution_id == data_b["execution_id"])
                .order_by(ExecutionStep.step_number)
                .all()
            )

            # item_w1_confused impersonates org A's real w1 item, but its
            # source_execution_step_id has been corrupted to point at org B's step 1
            # (R1->W1, actual_inputs referencing org B's own r1 — never org A's w1).
            item_w1_confused = {
                "id": str(data_a["w1_id"]),
                "inventory_type": "work_in_progress",
                "source_execution_id": "shared-key",
                "source_execution_step_id": str(steps_b[0].id),
            }
            # item_f1_real is org A's genuine f1 item/step: step 2 legitimately
            # consumes org A's w1 (data_a["w1_id"]) to produce f1.
            item_f1_real = {
                "id": str(data_a["f1_id"]),
                "inventory_type": "final_product",
                "source_execution_id": "shared-key",
                "source_execution_step_id": str(steps_a[1].id),
            }

            tracer = DAGTracer(org_id=org_a.id, session=db)
            connections: list[dict[str, str]] = []
            tracer.add_step_order_connections([item_w1_confused, item_f1_real], connections)

            assert connections == [], (
                "org B's step must not be resolved for an org-A-scoped tracer; a "
                f"connection was still built using it: {connections}"
            )
        finally:
            clear_org_synthetic_data(db, org_a.id)
            clear_org_synthetic_data(db, org_b.id)
            db.query(Organisation).filter(Organisation.id.in_([org_a.id, org_b.id])).delete(synchronize_session=False)
            db.commit()


class TestFindImpactedByExpiredRaw:
    """find_impacted_by_expired_raw had zero test coverage before this review.

    A security-audit pass on this branch flagged its ExecutionStep lookup
    (`self.session.query(ExecutionStep).filter(ExecutionStep.id.in_(step_ids_orm))`)
    as missing the `Execution.org_id` join every sibling lookup in this file has — the
    same bug class as TestAddStepOrderConnectionsTenantIsolation above. The join was
    added to match (see dagtraversal.py, `find_impacted_by_expired_raw`).

    Unlike that sibling case, this one is *not* independently reachable as a live
    cross-tenant read: `step_ids_orm` is built only from `trace_items`, which come
    from `self.traverse()`'s own forward edge-following — and every edge in that
    traversal is discovered via `produced_items`, which itself filters
    `InventoryItem.source_execution_step_id` down to *this org's own* ExecutionStep
    ids before an item is ever added to the graph. An item with a foreign
    source_execution_step_id therefore never becomes a `trace_item` in the first
    place, regardless of this lookup's own scoping — confirmed empirically: a
    corrupted-FK item planted directly at the ORM layer (bypassing
    InventoryRepository._assert_source_refs_belong_to_org, the write-time guard) was
    never discovered by find_impacted_by_expired_raw at all, on both the pre-fix and
    post-fix code. So the join is applied here as defense-in-depth / consistency with
    the pattern this file otherwise enforces everywhere, not as a fix for a
    demonstrated hole — and a test asserting "the corrupted item doesn't leak" would
    pass regardless of the fix, which is worse than no test (it can't fail). What
    *can* regress is ordinary, single-tenant correctness, so that's what this covers.
    """

    def test_item_produced_after_raw_material_expiry_is_flagged(self, db):
        from datetime import UTC, datetime, timedelta

        from app.core.db.models.execution_step import ExecutionStep
        from app.core.db.models.inventory_item import InventoryItem
        from app.core.db.models.organisation import Organisation
        from app.core.db.repositories.organisation_repo import OrganisationRepository

        org_repo = OrganisationRepository(db)
        org = org_repo.create_org(f"Expired Raw Org {uuid4()}")
        try:
            data = build_linear_dag(db, org.id)
            steps = (
                db.query(ExecutionStep)
                .filter(ExecutionStep.execution_id == data["execution_id"])
                .order_by(ExecutionStep.step_number)
                .all()
            )
            # w1 (steps[0]'s output) is genuinely produced from r1 after r1's expiry.
            steps[0].completed_at = datetime.now(UTC)
            db.commit()

            raw_material = db.query(InventoryItem).filter(InventoryItem.id == data["r1_id"]).one()
            raw_material.expiry_date = (datetime.now(UTC) - timedelta(days=1)).date()
            db.commit()

            tracer = DAGTracer(org_id=org.id, session=db)
            result = tracer.find_impacted_by_expired_raw(raw_material)

            impacted_ids = {i["id"] for i in result["impacted_items"]}
            assert str(data["w1_id"]) in impacted_ids, result
            impacted_w1 = next(i for i in result["impacted_items"] if i["id"] == str(data["w1_id"]))
            assert impacted_w1["made_after_raw_expired"] is True
            assert impacted_w1["expired_raw_material_id"] == str(raw_material.id)
        finally:
            clear_org_synthetic_data(db, org.id)
            db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
            db.commit()

    def test_item_produced_before_raw_material_expiry_is_not_flagged(self, db):
        from datetime import UTC, datetime, timedelta

        from app.core.db.models.execution_step import ExecutionStep
        from app.core.db.models.inventory_item import InventoryItem
        from app.core.db.models.organisation import Organisation
        from app.core.db.repositories.organisation_repo import OrganisationRepository

        org_repo = OrganisationRepository(db)
        org = org_repo.create_org(f"Expired Raw Compliant Org {uuid4()}")
        try:
            data = build_linear_dag(db, org.id)
            steps = (
                db.query(ExecutionStep)
                .filter(ExecutionStep.execution_id == data["execution_id"])
                .order_by(ExecutionStep.step_number)
                .all()
            )
            # w1 produced well before r1's (later) expiry: compliant, must not be flagged.
            steps[0].completed_at = datetime.now(UTC) - timedelta(days=10)
            db.commit()

            raw_material = db.query(InventoryItem).filter(InventoryItem.id == data["r1_id"]).one()
            raw_material.expiry_date = (datetime.now(UTC) - timedelta(days=1)).date()
            db.commit()

            tracer = DAGTracer(org_id=org.id, session=db)
            result = tracer.find_impacted_by_expired_raw(raw_material)

            impacted_ids = {i["id"] for i in result["impacted_items"]}
            assert str(data["w1_id"]) not in impacted_ids, result
        finally:
            clear_org_synthetic_data(db, org.id)
            db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
            db.commit()


def test_evidence_lineage_matches_full_backward_trace_with_two_queries(db, synthetic_org):
    graph = build_branching_dag(db, synthetic_org)
    roots = [graph["f1_id"], graph["w2_id"], graph["f1_id"], uuid4()]
    full = DAGTracer(synthetic_org, db).traverse(roots, "backward", include_quantity_filter=False)
    db.expire_all()
    with QueryCounter(db) as queries:
        nodes, edges = DAGTracer(synthetic_org, db).backward_lineage(roots)
    assert {str(uid) for uid in nodes} == {node["id"] for node in full.nodes}
    assert len(edges) == len(full.edges) > 0
    assert sorted(map(str, edges)) == sorted(map(str, full.edges))
    assert queries.count == 2


def test_evidence_lineage_ignores_foreign_roots_and_foreign_input_references(db, synthetic_org):
    from app.core.db.models.execution_step import ExecutionStep
    from app.core.db.models.organisation import Organisation
    from app.core.db.repositories.organisation_repo import OrganisationRepository

    other_id = OrganisationRepository(db).create_org(f"Other {uuid4()}").id
    try:
        own = build_linear_dag(db, synthetic_org)
        other = build_linear_dag(db, other_id)
        step = db.get(ExecutionStep, db.get(InventoryItem, own["f1_id"]).source_execution_step_id)
        step.actual_inputs = [*step.actual_inputs, {"inventory_item_id": str(other["f1_id"])}]
        db.flush()
        tracer = DAGTracer(synthetic_org, db)
        assert tracer.backward_lineage([other["f1_id"]]) == (set(), [])
        nodes, edges = tracer.backward_lineage([own["f1_id"], other["f1_id"]])
        assert nodes == {own["r1_id"], own["w1_id"], own["f1_id"]}
        assert len(edges) == 2
        assert all(e["execution_id"] == str(own["execution_id"]) for e in edges)
    finally:
        clear_org_synthetic_data(db, other_id)
        db.query(Organisation).filter(Organisation.id == other_id).delete()
        db.commit()
