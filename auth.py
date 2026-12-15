"""Signed bearer-token authentication for SHECODES patient APIs."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, Optional


def _secret() -> str:
    return os.environ.get("SHECODES_AUTH_SECRET", "").strip()


def auth_enabled() -> bool:
    return bool(_secret())


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode((value + padding).encode("ascii"))


def create_token(patient_id: str, role: str, ttl_seconds: int = 3600) -> Optional[str]:
    secret = _secret()
    if not secret:
        return None
    payload = {
        "patient_id": patient_id,
        "role": role,
        "exp": int(time.time()) + ttl_seconds,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
    return f"{_encode(raw)}.{_encode(signature)}"


def verify_token(token: str, patient_id: str, role: Optional[str] = None) -> bool:
    secret = _secret()
    if not secret:
        return True
    try:
        raw_b64, signature_b64 = token.split(".", 1)
        raw = _decode(raw_b64)
        supplied = _decode(signature_b64)
        expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
        if not hmac.compare_digest(supplied, expected):
            return False
        payload: Dict[str, Any] = json.loads(raw.decode("utf-8"))
        if payload.get("patient_id") != patient_id:
            return False
        if role and payload.get("role") != role:
            return False
        return int(payload.get("exp", 0)) >= int(time.time())
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, binascii.Error):
        return False


def token_role(token: str) -> Optional[str]:
    try:
        raw_b64 = token.split(".", 1)[0]
        payload = json.loads(_decode(raw_b64).decode("utf-8"))
        role = payload.get("role")
        return role if role in ("patient", "caregiver") else None
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, binascii.Error):
        return None


def credential_matches(patient_id: str, role: str, credential: str) -> bool:
    if role == "caregiver":
        expected = os.environ.get("SHECODES_CAREGIVER_PIN", "")
    else:
        expected = os.environ.get("SHECODES_PATIENT_PIN", "")
    return bool(expected) and hmac.compare_digest(credential, expected)
