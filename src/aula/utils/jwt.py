import base64
import json
import time
from typing import Any


def jwt_claims(jwt: str) -> dict[str, Any]:
    """Return the unverified claims of a JWT, ``{}`` when it cannot be read."""
    try:
        payload = jwt.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except IndexError, ValueError:
        return {}
    return claims if isinstance(claims, dict) else {}


def jwt_expired(jwt: str) -> bool:
    """Return whether the ``exp`` claim has passed, ``False`` when there is none to read."""
    exp = jwt_claims(jwt).get("exp")
    return isinstance(exp, int | float) and exp <= time.time()
