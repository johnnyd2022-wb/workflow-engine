"""Compliant Tools: the calculators page, the catalogue, and the solve dispatch.

Production tools retain the existing API and require the NZ Alcohol module.
The parent blueprint checks access before handling pages, redirects or API calls.
"""

from __future__ import annotations

from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from app.core.security.permissions import requires_auth
from app.features.compliant.tools.errors import CalculatorValidationError
from app.features.compliant.tools.registry import CALCULATORS, CATALOGUE
from app.observability import get_logger

logger = get_logger(__name__)

tools_bp = Blueprint("compliant_tools", __name__, template_folder="../frontend/templates")


@tools_bp.get("/compliant/tools")
@tools_bp.get("/core/tools")
@requires_auth
def tools_page():
    if request.path == "/compliant/tools":
        return redirect(url_for(".tools_page", tool=request.args.get("tool")))
    return render_template(
        "compliant/tools.html",
        active_page="core",
        calculators=CATALOGUE["calculators"],
    )


@tools_bp.route("/api/compliant/tools", methods=["GET"])
@requires_auth
def tools_catalogue():
    return jsonify(CATALOGUE), 200


@tools_bp.route("/api/compliant/tools/<key>/solve", methods=["POST"])
@requires_auth
def tools_solve(key: str):
    solver = CALCULATORS.get(key)
    if solver is None:
        return jsonify({"error": "unknown calculator"}), 404

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    try:
        result = solver(payload)
    except CalculatorValidationError as exc:
        logger.warning("compliant.tool_rejected", tool=key, reason=str(exc))
        return jsonify({"error": str(exc)}), 400
    except (OverflowError, ZeroDivisionError) as exc:
        # A product/quotient of two in-range but extreme inputs. Not a server fault —
        # turn it into the same 400 shape a CalculatorValidationError would produce.
        logger.warning("compliant.tool_rejected", tool=key, reason=f"arithmetic:{type(exc).__name__}")
        return jsonify({"error": "input magnitudes produced a result outside the representable range"}), 400

    logger.info("compliant.tool_solved", tool=key)
    return jsonify(result), 200
