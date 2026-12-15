"""WebAuthn for identities outside the tenant User realm.

Only challenge mechanics are shared. A signed session binds each challenge to its
realm, purpose and (for enrolment) the unchanged authenticated session. The
database consumes it before parsing, independently of the subsequent transaction.
"""

import json
import secrets
from datetime import UTC, datetime
from functools import wraps
from uuid import UUID

from flask import current_app, jsonify, request, session
from sqlalchemy.exc import IntegrityError
from webauthn import generate_registration_options, options_to_json, verify_registration_response
from webauthn.helpers import parse_authentication_credential_json, parse_registration_credential_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.core.db import db_session
from app.features.passkeys.config import relying_party
from app.features.passkeys.repositories.login_challenge_repo import LoginChallengeRepository
from app.features.passkeys.routes.payloads import PasswordlessVerifyInput, RegisterInput, credential_dict
from app.features.passkeys.services.assertions import verify_assertion
from app.features.passkeys.services.passkey_service import (
    CEREMONY_TIMEOUT_MS,
    CHALLENGE_BYTES,
    CHALLENGE_TTL,
    _answers_challenge,
    passwordless_options,
)


class RejectedError(Exception):
    """Never distinguish an unknown identity from a bad assertion."""


def ceremony(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        rp = relying_party(current_app.config)
        if rp is None:
            return jsonify(error="Passkeys are unavailable."), 404
        try:
            return function(db_session(), rp, *args, **kwargs)
        except RejectedError:
            db_session().rollback()
            return jsonify(error="Passkey verification failed. Try again or use another sign-in method."), 401

    return wrapped


def login_options(db, rp, realm, binding=""):
    issued = passwordless_options(db, rp)
    db.commit()
    session[realm + "_login"] = [str(issued.challenge_id), binding]
    return jsonify(options=issued.options)


def registration_options(db, rp, realm, binding, handle, name, existing):
    challenge = secrets.token_bytes(CHALLENGE_BYTES)
    now = datetime.now(UTC)
    options = generate_registration_options(
        rp_id=rp.rp_id,
        rp_name=rp.rp_name,
        user_id=handle,
        user_name=name,
        user_display_name=name,
        challenge=challenge,
        timeout=CEREMONY_TIMEOUT_MS,
        exclude_credentials=[PublicKeyCredentialDescriptor(id=k.credential_id) for k in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            require_resident_key=True,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    row = LoginChallengeRepository(db).issue_challenge(challenge, now, now + CHALLENGE_TTL)
    session[realm + "_register"] = [str(row.id), binding]
    db.commit()
    return jsonify(options=json.loads(options_to_json(options)))


def _consume(db, key, binding):
    pending = session.pop(key, None)
    if not pending:
        raise RejectedError
    challenge = LoginChallengeRepository(db).consume(UUID(pending[0]), datetime.now(UTC))
    db.commit()
    if not challenge or binding != pending[1]:
        raise RejectedError
    return challenge


def registration(db, rp, realm, binding):
    challenge = _consume(db, realm + "_register", binding)
    try:
        data = RegisterInput.model_validate(request.get_json(silent=True))
        parsed = parse_registration_credential_json(credential_dict(data.credential))
        verified = verify_registration_response(
            credential=parsed,
            expected_challenge=challenge,
            expected_rp_id=rp.rp_id,
            expected_origin=list(rp.origins),
            require_user_presence=True,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError):
        raise RejectedError from None
    if not verified.credential_id or len(verified.credential_id) > 1023:
        raise RejectedError
    return dict(
        credential_id=verified.credential_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
    )


def save(db, key):
    db.add(key)
    try:
        db.flush()
    except IntegrityError:
        raise RejectedError from None


def assertion(db, realm, binding=""):
    challenge = _consume(db, realm + "_login", binding)
    try:
        data = PasswordlessVerifyInput.model_validate(request.get_json(silent=True))
        parsed = parse_authentication_credential_json(credential_dict(data.credential))
    except (WebAuthnException, ValueError, TypeError):
        raise RejectedError from None
    if not parsed.response.user_handle or not _answers_challenge(parsed, challenge):
        raise RejectedError
    return parsed, challenge


def verified(rp, key, handle, parsed, challenge):
    """The caller holds a row lock and owns both the account checks and commit."""
    if key is None or not secrets.compare_digest(parsed.response.user_handle, handle):
        raise RejectedError
    try:
        result = verify_assertion(
            rp,
            parsed,
            challenge=challenge,
            credential_id=key.credential_id,
            public_key=key.public_key,
            sign_count=key.sign_count,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError):
        return False
    key.sign_count = result.new_sign_count
    key.last_used_at = datetime.now(UTC)
    return True
