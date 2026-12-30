"""The official seal of a signed contract: the same code every time that signed
contract is printed, and one no one can make without this server.

The code is a keyed fingerprint (HMAC-SHA256, keyed from the server's SECRET_KEY) of
what was signed: the contract and its version, the signing time, the figures and
clause wording frozen at signing, the signature and the template. Change any of
those and the code no longer matches; a made-up code matches nothing. The seal's
drawing and the page watermark are drawn from the code, so each signed contract
looks like no other.

Unsigned contracts have no seal. Later (the evidence step), the code is also saved
with the original signed PDF and shown on the public check page.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Optional

from app.core.config import get_settings
from app.services.document_art import SEAL_ALPHABET

_PURPOSE = b"rental-garage:contract-seal:v1"


def _key() -> bytes:
    return hmac.new(get_settings().SECRET_KEY.encode(), _PURPOSE, hashlib.sha256).digest()


def _signed_facts(contract: Any) -> bytes:
    signed_at = getattr(contract, "client_signed_at", None)
    facts = {
        "contract": contract.id,
        "tenant": contract.tenant_id,
        "number": contract.contract_number,
        "version": contract.version or 1,
        "signed_at": signed_at.isoformat() if signed_at else None,
        "terms": getattr(contract, "signed_terms", None),
        "clauses": getattr(contract, "signed_clauses", None),
        "signature": getattr(contract, "signature_image_path", None),
        "template": getattr(contract, "template", None),
    }
    return json.dumps(facts, sort_keys=True, default=str, separators=(",", ":")).encode()


def code(contract: Any) -> Optional[str]:
    """XXXX-XXXX-XXXX for a signed contract, None for one that isn't signed."""
    if not getattr(contract, "signed_by_client", False) or not getattr(contract, "client_signed_at", None):
        return None
    number = int.from_bytes(hmac.new(_key(), _signed_facts(contract), hashlib.sha256).digest(), "big")
    chars = []
    for _ in range(12):
        number, i = divmod(number, len(SEAL_ALPHABET))
        chars.append(SEAL_ALPHABET[i])
    c = "".join(chars)
    return f"{c[:4]}-{c[4:8]}-{c[8:]}"
