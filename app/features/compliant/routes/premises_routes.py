"""Manage Customs licences and their dated physical coverage (7.1c)."""

from uuid import UUID

from flask import Blueprint, g, jsonify, render_template
from sqlalchemy.exc import IntegrityError

from app.core.db import db_session
from app.core.db.models.audit_log import AuditLog
from app.core.security.permissions import requires_auth, requires_org_scope
from app.features.compliant.modules.nz_alcohol import licence_dates, premises
from app.features.compliant.routes.page_routes import _nz_alcohol_template_context
from app.features.compliant.routes.register_payloads import CustomsCoverageInput, CustomsDatesInput, CustomsLicenceInput
from app.utils.request_validation import InvalidInputError, read_json

premises_bp = Blueprint("compliant_premises", __name__, template_folder="../frontend/templates")


def _org():
    return UUID(str(g.current_org_id))


@premises_bp.get("/compliant/nz-alcohol/premises")
@requires_auth
@requires_org_scope
def premises_page():
    return render_template("compliant/premises.html", **_nz_alcohol_template_context())


@premises_bp.get("/api/compliant/nz-alcohol/premises")
@requires_auth
@requires_org_scope
def get_premises():
    return jsonify({**premises.overview(db_session, _org()), "date_changes": licence_dates.history(db_session, _org())})


def _create(kind, service, schema):
    try:
        row = service(db_session, _org(), read_json(schema).model_dump(mode="json"))
        db_session.add(
            AuditLog(
                org_id=_org(),
                user_id=g.current_user.id,
                action=f"customs_{kind}_created",
                entity=f"customs_{kind}",
                entity_id=row.id,
            )
        )
        db_session.commit()
    except InvalidInputError as exc:
        return exc.response()
    except ValueError as exc:
        db_session.rollback()
        return jsonify({"error": str(exc)}), 400
    except IntegrityError:
        db_session.rollback()
        return jsonify({"error": "This record conflicts with existing Customs coverage or licence details"}), 409
    return jsonify(premises.record_dict(row)), 201


@premises_bp.post("/api/compliant/nz-alcohol/cca-licences")
@requires_auth
@requires_org_scope
def add_licence():
    return _create("licence", premises.add_licence, CustomsLicenceInput)


@premises_bp.post("/api/compliant/nz-alcohol/cca-coverage")
@requires_auth
@requires_org_scope
def add_coverage():
    return _create("coverage", premises.add_coverage, CustomsCoverageInput)


def _dates(kind, row_id):
    """Without ``effect``, what the new dates would do, saving nothing. With it, save them."""
    try:
        data = read_json(CustomsDatesInput).model_dump(mode="json")
        if data["effect"] is None:
            effect = licence_dates.preview(db_session, _org(), kind, row_id, data)
            db_session.rollback()
            return jsonify({"saved": False, "effect": effect})
        effect = licence_dates.save(db_session, _org(), kind, row_id, data, g.current_user.id)
        db_session.add(
            AuditLog(
                org_id=_org(),
                user_id=g.current_user.id,
                action=f"customs_{kind}_dates_changed",
                entity=f"customs_{kind}",
                entity_id=row_id,
            )
        )
        db_session.commit()
    except InvalidInputError as exc:
        return exc.response()
    except LookupError:
        db_session.rollback()
        return jsonify({"error": "That licence or area isn't on your register"}), 404
    except licence_dates.DatesChangedError as exc:
        db_session.rollback()
        return jsonify({"error": str(exc), "effect": exc.effect}), 409
    except ValueError as exc:
        db_session.rollback()
        return jsonify({"error": str(exc)}), 400
    except IntegrityError:
        db_session.rollback()
        return jsonify({"error": "These dates overlap other Customs coverage of the same area"}), 409
    return jsonify({"saved": True, "effect": effect})


@premises_bp.post("/api/compliant/nz-alcohol/cca-licences/<uuid:licence_id>/dates")
@requires_auth
@requires_org_scope
def correct_licence_dates(licence_id):
    return _dates("licence", licence_id)


@premises_bp.post("/api/compliant/nz-alcohol/cca-coverage/<uuid:coverage_id>/dates")
@requires_auth
@requires_org_scope
def correct_coverage_dates(coverage_id):
    return _dates("coverage", coverage_id)
