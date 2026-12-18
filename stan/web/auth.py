"""Owner-Authentifizierung für die Web-UI: PBKDF2-Passwort, signierte Session, CSRF-Token."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

ITERATIONS = 390_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algo, it, salt, dk = stored.split("$")
        assert algo == "pbkdf2_sha256"
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except Exception:
        return False


class Sessions:
    def __init__(self, secret: str, hours: int):
        self.secret = secret.encode()
        self.ttl = hours * 3600

    def _sig(self, msg: str) -> str:
        return hmac.new(self.secret, msg.encode(), hashlib.sha256).hexdigest()

    def issue(self) -> str:
        msg = f"{int(time.time()) + self.ttl}.{secrets.token_hex(16)}"
        return f"{msg}.{self._sig(msg)}"

    def valid(self, token: str | None) -> bool:
        if not token or token.count(".") != 2:
            return False
        exp, nonce, sig = token.split(".")
        if not hmac.compare_digest(sig, self._sig(f"{exp}.{nonce}")):
            return False
        return int(exp) > time.time()

    def csrf(self, token: str) -> str:
        return self._sig("csrf:" + token)[:32]

    def csrf_ok(self, token: str | None, header: str | None) -> bool:
        return bool(token and header and hmac.compare_digest(self.csrf(token), header))
