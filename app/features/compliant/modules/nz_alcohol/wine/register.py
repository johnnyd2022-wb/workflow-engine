"""Wine compliance register (docs/wine-compliance-plan.md §6): the WSMP checklist, problem
reports, label approvals and the export register, all as ordinary compliance records.

No new tables: every entry is a `ComplianceRecord` under its framework and control, so it
gets the evidence files, owners, due dates and audit history Customs and NP already use.
Where production already holds the fact (intake declarations, the trace, recall drills,
label checks), the checklist reads it live instead of asking for a record.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Final
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.utils.time import nz_date_words
from app.features.compliant.models import ComplianceRecord
from app.features.compliant.modules.nz_alcohol.catalogue import framework_applies, framework_by_slug
from app.features.compliant.record_state import closing, is_closing, settle

WINE_FRAMEWORKS: Final = ("wine-standards", "wine-export", "swnz", "organic-wine")
LIVE_CONTROLS: Final = {
    "grape-intake",
    "inputs-processing-aids",
    "lab-release",
    "trace-mass-balance",
    "recall",
    "label-claims",
    "wsmp-registration",
    "small-winemaker-exemption",
}
SETTING_FLAGS: Final = ("wine_exporter", "wine_swnz", "wine_organic")
EXPORT_LEVY_PER_L: Final = Decimal("0.0037")  # Wine Amendment Regulations 2026, from 1 Jul 2026
EXPORT_LEVY_FREE_L: Final = Decimal(200000)
TRADE_SAMPLE_MAX_L: Final = Decimal(110)
SMALL_TRADE_MAX_L: Final = Decimal(27)
ELIGIBLE_FOR: Final = {"packaged": timedelta(days=730), "bulk": timedelta(days=91)}
DUE_SOON_DAYS: Final = 30
CONSIGNMENT_KINDS: Final = ("commercial", "trade_sample", "small_trade")
RELEASED: Final = "Yes, analysis checked"


class RegisterError(ValueError):
    """A refusal with a message the page can show as-is."""


def _text(data: dict, key: str, label: str, *, required: bool = True, max_len: int = 200) -> str | None:
    value = str((data or {}).get(key) or "").strip()
    if required and not value:
        raise RegisterError(f"{label} is required")
    if len(value) > max_len:
        raise RegisterError(f"{label} is too long")
    return value or None


def _day(data: dict, key: str, label: str, *, required: bool = False) -> date | None:
    raw = (data or {}).get(key)
    if not raw:
        if required:
            raise RegisterError(f"{label} is required")
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise RegisterError(f"{label} must be a date") from None


def _litres(data: dict, key: str, label: str) -> Decimal:
    try:
        value = Decimal(str((data or {}).get(key)).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise RegisterError(f"{label} must be a number of litres") from None
    if not value.is_finite() or value <= 0 or value > Decimal(10_000_000):
        raise RegisterError(f"{label} must be more than 0 litres")
    return value


def _stored(value) -> Decimal:
    """A stored quantity as a finite Decimal; anything unreadable (NaN, text) counts as 0, so a
    bad row can't break the register or make a comparison raise."""
    try:
        number = Decimal(str(value if value is not None else 0).strip())
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def _records(session: Session, org_id: UUID, framework: str, control: str | None = None) -> list[ComplianceRecord]:
    query = session.query(ComplianceRecord).filter(
        ComplianceRecord.org_id == org_id, ComplianceRecord.framework_slug == framework
    )
    if control:
        query = query.filter(ComplianceRecord.control_id == control)
    return query.order_by(ComplianceRecord.created_at.desc()).all()


def _add(session: Session, org_id: UUID, user_id, **fields) -> ComplianceRecord:
    record = ComplianceRecord(org_id=org_id, created_by_user_id=user_id, owner_user_id=user_id, **fields)
    session.add(record)
    session.flush()
    return record


def record_dict(row: ComplianceRecord) -> dict:
    return {
        "id": str(row.id),
        "framework": row.framework_slug,
        "control": row.control_id,
        "type": row.record_type,
        "status": row.status,
        "title": row.title,
        "due_date": row.due_date.isoformat() if row.due_date else None,
        "period_start": row.period_start.isoformat() if row.period_start else None,
        "evidence_reference": row.evidence_reference,
        "details": row.details or {},
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ---------------------------------------------------------------------------------------
# Checklist
# ---------------------------------------------------------------------------------------


def applicable_frameworks(settings: dict) -> list[dict]:
    out = []
    for slug in WINE_FRAMEWORKS:
        framework = framework_by_slug(slug)
        if framework and framework_applies(framework["applies_to"], settings, None):
            out.append(framework)
    return out


def _record_status(rows: list[ComplianceRecord], today: date) -> tuple[str, str, ComplianceRecord | None, str | None]:
    """Status, why, the record it rests on, and that record's id when a person can close it."""
    settled = settle(rows, today)
    if settled.open:
        latest = settled.open[0]
        due = latest.due_date
        more = f" ({len(settled.open)} open)" if len(settled.open) > 1 else ""
        if due and due < today:
            return "overdue", f"Open, was due {due:%-d %b %Y}{more}", latest, str(latest.id)
        return "due", f"Open{f', due {due:%-d %b %Y}' if due else ''}{more}", latest, str(latest.id)
    if settled.lapsed:
        latest = settled.lapsed[0]
        closable = str(latest.id) if settled.closable(latest) else None
        return "overdue", f"Next one was due {latest.due_date:%-d %b %Y}", latest, closable
    if not settled.current:
        return "missing", "Nothing recorded yet", None, None
    latest = settled.current[0]
    if closed := closing(settled, latest):
        return "ok", f"Closed {nz_date_words(closed['at'])} by {closed['by']}: {closed['note']}", latest, None
    due = latest.due_date
    if due and (due - today).days <= DUE_SOON_DAYS:
        return "due", f"Next due {due:%-d %b %Y}", latest, None
    when = latest.created_at.date() if latest.created_at else today
    return "ok", f"Recorded {when:%-d %b %Y}" + (f", next due {due:%-d %b %Y}" if due else ""), latest, None


def checklist(session: Session, org_id: UUID, settings: dict, live: dict, today: date) -> list[dict]:
    """One group per applicable framework; each control says where it stands and why."""
    plan_mode = ((settings.get("wine_plan") or {}).get("mode")) or None
    groups = []
    for framework in applicable_frameworks(settings):
        rows_by_control: dict[str, list[ComplianceRecord]] = {}
        for row in _records(session, org_id, framework["slug"]):
            rows_by_control.setdefault(row.control_id, []).append(row)
        items = []
        for control_id, text in framework["controls"]:
            if framework["slug"] == "wine-standards":
                if control_id == "small-winemaker-exemption" and plan_mode != "exempt":
                    continue
                if control_id in ("wsmp-registration", "wsmp-verification", "wsmp-changes") and plan_mode == "exempt":
                    continue
            if framework["slug"] == "wine-standards" and control_id in live:
                status, detail = live[control_id]
                source = "production"
                latest = close_id = None
            else:
                status, detail, latest, close_id = _record_status(rows_by_control.get(control_id, []), today)
                # Checks with their own form: the export register and the problem report.
                source = {
                    ("wine-export", "batch-eligibility"): "eligibility",
                    ("wine-export", "customs-export-clearance"): "consignment",
                    ("wine-standards", "nonconformance"): "problem",
                }.get((framework["slug"], control_id), "record")
                if source == "problem" and status == "missing":
                    status, detail = "ok", "No problems reported"
            items.append(
                {
                    "framework": framework["slug"],
                    "control": control_id,
                    "text": text,
                    "status": status,
                    "detail": detail,
                    "source": source,
                    "close_id": close_id,
                    "latest": record_dict(latest) if latest else None,
                }
            )
        order = {"overdue": 0, "missing": 1, "due": 2, "review": 3, "ok": 4}
        items.sort(key=lambda i: order.get(i["status"], 5))
        groups.append(
            {
                "framework": framework["slug"],
                "name": framework["name"],
                "source_url": framework["source_url"],
                "items": items,
            }
        )
    return groups


def add_control_record(session: Session, org_id: UUID, user_id, settings: dict, data: dict) -> ComplianceRecord:
    framework_slug = _text(data, "framework", "Framework")
    framework = next((f for f in applicable_frameworks(settings) if f["slug"] == framework_slug), None)
    if framework is None:
        raise RegisterError("That framework doesn't apply to your business")
    control = _text(data, "control", "Check")
    if control not in {c for c, _ in framework["controls"]}:
        raise RegisterError("Unknown check for this framework")
    record_type = {
        "staff-hygiene": "competency",
        "nonconformance": "incident",
        "wsmp-changes": "lodgement",
        "nzw-levy": "lodgement",
    }.get(control, "attestation")
    return _add(
        session,
        org_id,
        user_id,
        framework_slug=framework_slug,
        control_id=control,
        record_type=record_type,
        status="complete",
        title=_text(data, "title", "What was done", max_len=255),
        period_start=_day(data, "done_on", "Date") or date.today(),
        due_date=_day(data, "next_due", "Next due"),
        evidence_reference=_text(data, "evidence_reference", "Evidence", required=False, max_len=1024),
        source_refs=[],
        details={},
    )


# ---------------------------------------------------------------------------------------
# Problems: CNC / ENC / recall decision -> 24-hour clock and a hold on the wine
# ---------------------------------------------------------------------------------------

PROBLEM_KINDS: Final = {
    "critical": "Critical non-compliance",
    "export": "Export non-compliance",
    "recall": "Decision to recall",
}


def report_problem(session: Session, org_id: UUID, user_id, data: dict, *, now: datetime | None = None) -> dict:
    """Records the problem with a 24-hour MPI notification due, and holds the lot so it can't
    be used, sold or dispatched until someone releases it with a reason."""
    from app.core.db.models.inventory_item import InventoryItem
    from app.core.services import lot_holds

    now = now or datetime.now(UTC)
    kind = (data or {}).get("kind")
    if kind not in PROBLEM_KINDS:
        raise RegisterError("Choose what kind of problem this is")
    what = _text(data, "description", "What happened", max_len=500)
    lot = None
    if (data or {}).get("lot_id"):
        try:
            lot_id = UUID(str(data["lot_id"]))
        except ValueError:
            raise RegisterError("Choose the wine lot affected") from None
        lot = (
            session.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.id == lot_id)
            .one_or_none()
        )
        if lot is None:
            raise RegisterError("Choose the wine lot affected")
    record = _add(
        session,
        org_id,
        user_id,
        framework_slug="wine-standards",
        control_id="nonconformance",
        record_type="incident",
        status="open",
        title=f"{PROBLEM_KINDS[kind]}: {what}"[:255],
        period_start=now.date(),
        due_date=(now + timedelta(hours=24)).date(),
        source_refs=[str(lot.id)] if lot else [],
        details={
            "kind": kind,
            "notify_mpi_by": (now + timedelta(hours=24)).isoformat(),
            "lot_id": str(lot.id) if lot else None,
        },
    )
    hold = None
    if lot is not None:
        try:
            hold = lot_holds.place_hold(session, org_id, lot.id, f"{PROBLEM_KINDS[kind]}: {what}"[:300], user_id)
        except ValueError:
            hold = None  # already held: the existing hold keeps it out of use
    return {
        "record": record_dict(record),
        "notify_mpi_by": (now + timedelta(hours=24)).isoformat(),
        "held": bool(hold),
        "lot": {"id": str(lot.id), "name": lot.name} if lot else None,
    }


# ---------------------------------------------------------------------------------------
# Label approval: fingerprinted, lapses when the facts behind it change
# ---------------------------------------------------------------------------------------


def label_fingerprint(preflight: dict) -> str:
    facts = sorted(
        (i["key"], i["status"], i["detail"]) for i in preflight.get("items", []) if i["key"] != "label-approval"
    )
    return hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode()).hexdigest()[:20]


def latest_label_approvals(session: Session, org_id: UUID) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in _records(session, org_id, "wine-standards", "label-claims"):
        lot = (row.details or {}).get("lot_id")
        if lot and lot not in out:
            out[lot] = {"fingerprint": (row.details or {}).get("fingerprint"), "at": row.created_at, "title": row.title}
    return out


def approve_label(session: Session, org_id: UUID, user_id, lot: dict, preflight: dict, data: dict) -> ComplianceRecord:
    if preflight.get("status") == "missing":
        raise RegisterError("Fill in the missing records before approving this label")
    version = _text(data, "label_version", "Label artwork version", max_len=120)
    return _add(
        session,
        org_id,
        user_id,
        framework_slug="wine-standards",
        control_id="label-claims",
        record_type="attestation",
        status="complete",
        title=f"Label {version} approved for {lot['name']}"[:255],
        period_start=date.today(),
        evidence_reference=_text(data, "evidence_reference", "Artwork file", required=False, max_len=1024),
        source_refs=[lot["id"]],
        details={"lot_id": lot["id"], "fingerprint": label_fingerprint(preflight), "label_version": version},
    )


# ---------------------------------------------------------------------------------------
# Export register: eligibility per batch, consignments against it, levy for the year
# ---------------------------------------------------------------------------------------


def _levy_year(day: date) -> tuple[date, date]:
    start = date(day.year if day.month >= 7 else day.year - 1, 7, 1)
    return start, date(start.year + 1, 6, 30)


def _shipment(row: ComplianceRecord) -> dict:
    """What a record under this check says about a shipment. Its details can be anything: a ticked checklist item has
    none, and a record added another way can hold whatever it was sent. What can't be read is None.

    ``kind`` and ``eligibility_id`` are exactly as stored: the levy and what's left of an eligibility depend on them,
    so tidying them would change those figures. The rest is only shown."""
    details = row.details if isinstance(row.details, dict) else {}

    def stored(key):
        value = details.get(key)
        return value if isinstance(value, str) else None

    def words(key):
        return (stored(key) or "").strip() or None

    try:
        lot_id = UUID(words("lot_id") or "")
    except ValueError:
        lot_id = None
    return {
        "kind": stored("kind"),
        "litres": _stored(details.get("litres")),
        "market": words("market"),
        "consignee": words("consignee"),
        "eligibility_id": stored("eligibility_id"),
        "lot_id": lot_id,
    }


def _clearances(session: Session, org_id: UUID) -> list[tuple[ComplianceRecord, dict]]:
    """Every record of Customs clearance with its ``_shipment``, the latest to ship first."""
    rows = [
        r
        for r in _records(session, org_id, "wine-export", "customs-export-clearance")
        if r.status != "superseded" and not is_closing(r)
    ]
    rows.sort(key=lambda r: (r.period_start or date.min, r.created_at, r.id), reverse=True)
    return [(r, _shipment(r)) for r in rows]


def _consignments(clearances: list[tuple[ComplianceRecord, dict]]) -> list[tuple[ComplianceRecord, dict]]:
    """The ones that are shipments, not proof that the check was done."""
    return [(row, sent) for row, sent in clearances if sent["kind"] in CONSIGNMENT_KINDS and sent["litres"] > 0]


def _consignment_dicts(session: Session, org_id: UUID, rows: list[tuple[ComplianceRecord, dict]]) -> list[dict]:
    lots = {sent["lot_id"] for _row, sent in rows if sent["lot_id"]}
    names = {}
    if lots:
        found = session.query(InventoryItem.id, InventoryItem.name)
        names = dict(found.filter(InventoryItem.org_id == org_id, InventoryItem.id.in_(lots)).tuples())
    return [
        {
            **record_dict(row),
            "details": {
                **sent,
                "litres": format(sent["litres"], "f"),
                "lot_id": str(sent["lot_id"]) if sent["lot_id"] else None,
            },
            "lot_name": names.get(sent["lot_id"]),
        }
        for row, sent in rows
    ]


def older_consignments(session: Session, org_id: UUID, before: UUID, limit: int) -> dict:
    """The shipments after ``before`` in that order, and whether any are left after those.
    Raises ``LookupError`` when it isn't one of them."""
    rows = _consignments(_clearances(session, org_id))
    for index, (row, _sent) in enumerate(rows, start=1):
        if row.id == before:
            page = _consignment_dicts(session, org_id, rows[index : index + limit])
            return {"consignments": page, "has_more": index + limit < len(rows)}
    raise LookupError("There is no such consignment")


def export_register(session: Session, org_id: UUID, today: date) -> dict:
    eligibilities = [
        r
        for r in _records(session, org_id, "wine-export", "batch-eligibility")
        if r.status != "superseded" and not is_closing(r)
    ]
    clearances = _clearances(session, org_id)
    consignments = _consignments(clearances)
    shipped: dict[str, Decimal] = {}
    for _row, sent in clearances:
        key = sent["eligibility_id"]
        if key and sent["kind"] != "trade_sample":
            shipped[key] = shipped.get(key, Decimal(0)) + sent["litres"]
    rows = []
    for row in eligibilities:
        d = row.details or {}
        eligible = _stored(d.get("eligible_litres"))
        used = shipped.get(str(row.id), Decimal(0))
        expires = date.fromisoformat(d["expires_on"]) if d.get("expires_on") else None
        rows.append(
            {
                **record_dict(row),
                "lot_id": d.get("lot_id"),
                "lot_name": d.get("lot_name"),
                "eligible_litres": float(eligible),
                "exported_litres": float(used),
                "remaining_litres": float(max(Decimal(0), eligible - used)),
                "expires_on": expires.isoformat() if expires else None,
                "current": bool(expires and expires >= today and eligible > used),
            }
        )
    start, end = _levy_year(today)
    year_l = sum(
        (
            sent["litres"]
            for row, sent in clearances
            if row.period_start and start <= row.period_start <= end and sent["kind"] == "commercial"
        ),
        Decimal(0),
    )
    levy = max(Decimal(0), year_l - EXPORT_LEVY_FREE_L) * EXPORT_LEVY_PER_L
    return {
        "eligibilities": rows,
        "consignments": _consignment_dicts(session, org_id, consignments[:100]),
        "consignment_total": len(consignments),
        "levy": {
            "year_start": start.isoformat(),
            "year_end": end.isoformat(),
            "litres_exported": float(year_l),
            "levy_free_litres": float(EXPORT_LEVY_FREE_L),
            "levy_due": float(levy.quantize(Decimal("0.01"))),
            "rate_per_litre": float(EXPORT_LEVY_PER_L),
        },
    }


def _assert_exportable(session: Session, org_id: UUID, lot: dict | None) -> None:
    """Fail closed: wine that is on quality hold, or bottled and not released, isn't exported.
    The hold guard on stock writes can't catch this, because recording an export moves no stock."""
    from app.core.services.lot_holds import open_holds

    if lot is None:
        raise RegisterError("Choose the wine lot being exported")
    if lot.get("role") == "bottle" and lot.get("released") is not True:
        raise RegisterError(f"{lot['name']} isn't released for sale yet, so it can't be exported")
    held = open_holds(session, org_id, [UUID(lot["id"])])
    if held:
        reason = next(iter(held.values())).reason
        raise RegisterError(f"{lot['name']} is on quality hold ({reason}), so it can't be exported")


def add_eligibility(
    session: Session, org_id: UUID, user_id, settings: dict, lot: dict, data: dict, today: date
) -> ComplianceRecord:
    if ((settings.get("wine_plan") or {}).get("mode")) == "exempt":
        raise RegisterError("Wine made under the small winemaker exemption can't be exported")
    if not settings.get("wine_exporter"):
        raise RegisterError("Turn on exporting in your wine plan first")
    if lot.get("role") == "bottle" and lot.get("released") is not True:
        raise RegisterError("Release this lot for sale at bottling before applying for export eligibility")
    _assert_exportable(session, org_id, lot)
    form = (data or {}).get("form")
    if form not in ELIGIBLE_FOR:
        raise RegisterError("Say whether the wine is packaged or bulk")
    granted = _day(data, "granted_on", "Eligibility date", required=True)
    if granted > today:
        raise RegisterError("Eligibility can't be dated in the future")
    reference = _text(data, "ees_reference", "MPI eligibility (EES) reference", max_len=120)
    litres = _litres(data, "eligible_litres", "Eligible volume")
    markets = [m.strip() for m in str((data or {}).get("markets") or "").split(",") if m.strip()][:20]
    expires = granted + ELIGIBLE_FOR[form]
    return _add(
        session,
        org_id,
        user_id,
        framework_slug="wine-export",
        control_id="batch-eligibility",
        record_type="attestation",
        status="complete",
        title=f"Export eligibility {reference} for {lot['name']}"[:255],
        period_start=granted,
        due_date=expires,
        evidence_reference=reference,
        source_refs=[lot["id"]],
        details={
            "lot_id": lot["id"],
            "lot_name": lot["name"],
            "form": form,
            "eligible_litres": str(litres),
            "expires_on": expires.isoformat(),
            "markets": markets,
        },
    )


def add_consignment(
    session: Session, org_id: UUID, user_id, settings: dict, data: dict, today: date, lot_lookup
) -> ComplianceRecord:
    """Record a shipment. `lot_lookup(lot_id)` returns the wine lot (role, released) whatever its
    stock, since a consignment is usually recorded after the wine has gone out. Every consignment names its lot, trade samples included, and the lot must be
    released and not on hold. Commercial and small-trade shipments draw on an eligibility,
    whose row is locked while its balance is recounted, so two shipments can't overdraw it."""
    if ((settings.get("wine_plan") or {}).get("mode")) == "exempt":
        raise RegisterError("Wine made under the small winemaker exemption can't be exported")
    kind = (data or {}).get("kind")
    if kind not in CONSIGNMENT_KINDS:
        raise RegisterError("Choose the kind of consignment")
    litres = _litres(data, "litres", "Volume")
    shipped_on = _day(data, "shipped_on", "Ship date", required=True)
    market = _text(data, "market", "Destination market", max_len=80)
    consignee = _text(data, "consignee", "Consignee", max_len=200)
    if kind == "trade_sample" and litres > TRADE_SAMPLE_MAX_L:
        raise RegisterError("Trade samples are exempt only up to 110 L in one consignment")
    if kind == "small_trade" and litres > SMALL_TRADE_MAX_L:
        raise RegisterError("The small trade consignment exemption is up to 27 L")
    customs_ref = _text(data, "customs_entry", "Customs export entry", required=kind == "commercial", max_len=120)
    if kind == "trade_sample" and str((data or {}).get("not_for_sale_marked") or "").lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        raise RegisterError("Trade sample bottles must be marked “not for sale”")

    eligibility_row = None
    if kind == "trade_sample":
        lot = lot_lookup((data or {}).get("lot_id"))
    else:
        try:
            eligibility_id = UUID(str((data or {}).get("eligibility_id")))
        except ValueError:
            raise RegisterError("Choose the export eligibility this wine ships under") from None
        # Serialise shipments against this eligibility: a second request waits here until the
        # first commits, then recounts and sees its litres.
        eligibility_row = (
            session.query(ComplianceRecord)
            .filter(
                ComplianceRecord.org_id == org_id,
                ComplianceRecord.id == eligibility_id,
                ComplianceRecord.framework_slug == "wine-export",
                ComplianceRecord.control_id == "batch-eligibility",
                ComplianceRecord.status != "superseded",
            )
            .with_for_update()
            .one_or_none()
        )
        if eligibility_row is None:
            raise RegisterError("Choose the export eligibility this wine ships under")
        d = eligibility_row.details or {}
        lot = lot_lookup(d.get("lot_id"))
        if lot is None:
            raise RegisterError("The wine lot this eligibility was granted for no longer exists")
        expires = date.fromisoformat(d["expires_on"]) if d.get("expires_on") else None
        if expires and shipped_on > expires:
            raise RegisterError(f"That eligibility expired on {expires.isoformat()}: re-apply before shipping")
        markets = d.get("markets") or []
        if markets and market not in markets:
            raise RegisterError(f"That eligibility doesn't cover {market}")
        used = sum(
            (
                _stored((row.details or {}).get("litres"))
                for row in _records(session, org_id, "wine-export", "customs-export-clearance")
                if row.status != "superseded" and (row.details or {}).get("eligibility_id") == str(eligibility_row.id)
            ),
            Decimal(0),
        )
        remaining = max(Decimal(0), _stored(d.get("eligible_litres")) - used)
        if litres > remaining:
            raise RegisterError(f"Only {remaining:g} L of that eligibility is left")
    _assert_exportable(session, org_id, lot)
    return _add(
        session,
        org_id,
        user_id,
        framework_slug="wine-export",
        control_id="customs-export-clearance",
        record_type="lodgement",
        status="complete",
        title=f"{litres:g} L to {consignee}, {market}"[:255],
        period_start=shipped_on,
        evidence_reference=customs_ref,
        source_refs=[lot["id"]],
        details={
            "kind": kind,
            "litres": str(litres),
            "market": market,
            "consignee": consignee,
            "lot_id": lot["id"],
            "eligibility_id": str(eligibility_row.id) if eligibility_row else None,
        },
    )
