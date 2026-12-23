import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, List, Optional, Tuple

from fastapi import Depends, HTTPException, Request, Response, WebSocket, status
from sqlalchemy.orm import Session

from .database import get_db
from .models import Counselor, Student

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Password Hashing (PBKDF2-HMAC-SHA256 with per-password random salt)
# ---------------------------------------------------------------------------
PBKDF2_ALGORITHM = "sha256"
PBKDF2_ITERATIONS = 600_000
PBKDF2_SALT_BYTES = 16
PASSWORD_HASH_PREFIX = "pbkdf2_sha256"

# Precomputed dummy hash to equalize timing when a user is not found
_DUMMY_HASH = (
    f"{PASSWORD_HASH_PREFIX}${PBKDF2_ITERATIONS}$"
    f"{'00' * PBKDF2_SALT_BYTES}$"
    f"{hashlib.pbkdf2_hmac(PBKDF2_ALGORITHM, b'dummy-password', bytes(PBKDF2_SALT_BYTES), PBKDF2_ITERATIONS).hex()}"
)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(PBKDF2_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        PBKDF2_ALGORITHM,
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )
    return f"{PASSWORD_HASH_PREFIX}${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False

    # Modern salted PBKDF2 format: pbkdf2_sha256$<iterations>$<salt_hex>$<digest_hex>
    if stored_hash.startswith(f"{PASSWORD_HASH_PREFIX}$"):
        parts = stored_hash.split("$")
        if len(parts) != 4:
            return False
        _, iter_str, salt_hex, expected_hex = parts
        try:
            iterations = int(iter_str)
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(expected_hex)
        except ValueError:
            return False
        if iterations < 10_000:
            return False
        actual = hashlib.pbkdf2_hmac(
            PBKDF2_ALGORITHM,
            password.encode("utf-8"),
            salt,
            iterations,
        )
        return hmac.compare_digest(actual, expected)

    # Legacy unsalted SHA-256 hex digest (64 hex chars) - verified only for migration
    if re.fullmatch(r"[0-9a-f]{64}", stored_hash):
        legacy_digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
        return hmac.compare_digest(legacy_digest, stored_hash)

    return False


def verify_dummy_password(password: str) -> None:
    verify_password(password, _DUMMY_HASH)


def password_needs_rehash(stored_hash: str) -> bool:
    if not stored_hash.startswith(f"{PASSWORD_HASH_PREFIX}$"):
        return True
    parts = stored_hash.split("$")
    if len(parts) != 4:
        return True
    try:
        return int(parts[1]) < PBKDF2_ITERATIONS
    except ValueError:
        return True


# ---------------------------------------------------------------------------
# Signed Session Tokens (HMAC-SHA256, stdlib only)
# ---------------------------------------------------------------------------
AUTH_COOKIE_NAME = "mindmate_session"
TOKEN_TTL_SECONDS = int(os.environ.get("AUTH_TOKEN_TTL_SECONDS", "28800"))  # 8 hours

_ephemeral_secret: Optional[str] = None
_secret_lock = threading.Lock()


def _get_signing_key() -> bytes:
    env_secret = os.environ.get("AUTH_SECRET_KEY", "").strip()
    if env_secret:
        if len(env_secret) < 32:
            logger.warning("AUTH_SECRET_KEY is shorter than 32 characters; please use a longer random secret.")
        return env_secret.encode("utf-8")

    global _ephemeral_secret
    with _secret_lock:
        if _ephemeral_secret is None:
            _ephemeral_secret = secrets.token_urlsafe(48)
            logger.warning(
                "AUTH_SECRET_KEY not set in environment; generated an ephemeral per-process key. "
                "Set AUTH_SECRET_KEY in .env for persistent sessions."
            )
        return _ephemeral_secret.encode("utf-8")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def create_access_token(user_id: int, role: str, ttl_seconds: int = TOKEN_TTL_SECONDS) -> str:
    if role not in ("student", "counselor"):
        raise ValueError("Invalid role for access token.")
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "role": role,
        "iat": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(16),
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(_get_signing_key(), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


def verify_access_token(token: str) -> Optional[dict]:
    if not token or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    header_b64, payload_b64, sig_b64 = parts
    try:
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(_get_signing_key(), signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None

        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        if header.get("alg") != "HS256" or header.get("typ") != "JWT":
            return None

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        exp = payload.get("exp")
        sub = payload.get("sub")
        role = payload.get("role")
        if not isinstance(exp, int) or exp < int(time.time()):
            return None
        if role not in ("student", "counselor"):
            return None
        user_id = int(sub)
        if user_id <= 0:
            return None
        return {"user_id": user_id, "role": role, "exp": exp, "jti": payload.get("jti")}
    except Exception:
        return None


def set_auth_cookie(response: Response, token: str, request: Optional[Request] = None) -> None:
    secure_env = os.environ.get("COOKIE_SECURE", "false").strip().lower() == "true"
    forwarded_proto = ""
    if request is not None and _trust_proxy_headers():
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    is_https_request = request is not None and (request.url.scheme == "https" or forwarded_proto == "https")
    secure = secure_env or is_https_request
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=TOKEN_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(key=AUTH_COOKIE_NAME, path="/")


def _extract_token_from_headers_or_cookies(headers, cookies) -> Optional[str]:
    auth_header = headers.get("authorization") or headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    cookie_token = cookies.get(AUTH_COOKIE_NAME)
    if cookie_token:
        return cookie_token
    return None


def get_current_principal(request: Request) -> dict:
    token = _extract_token_from_headers_or_cookies(request.headers, request.cookies)
    principal = verify_access_token(token) if token else None
    if not principal:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


def require_student(
    principal: dict = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> Student:
    if principal["role"] != "student":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student access required.",
        )
    student = db.query(Student).filter(Student.id == principal["user_id"]).first()
    if not student:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account not found or no longer active.",
        )
    return student


def require_counselor(
    principal: dict = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> Counselor:
    if principal["role"] != "counselor":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authorized counselor access required.",
        )
    counselor = db.query(Counselor).filter(Counselor.id == principal["user_id"]).first()
    if not counselor:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Counselor account not found or no longer active.",
        )
    return counselor


def authenticate_websocket(websocket: WebSocket, db: Session, expected_role: str):
    origin = websocket.headers.get("origin")
    host = websocket.headers.get("host")
    forwarded_host = websocket.headers.get("x-forwarded-host") if _trust_proxy_headers() else None
    if not is_origin_allowed(origin, host, forwarded_host):
        logger.warning(
            f"WebSocket rejected due to disallowed Origin (origin={origin!r}, host={host!r}, forwarded_host={forwarded_host!r})."
        )
        return None
    token = _extract_token_from_headers_or_cookies(websocket.headers, websocket.cookies)
    principal = verify_access_token(token) if token else None
    if not principal or principal["role"] != expected_role:
        return None
    if expected_role == "student":
        return db.query(Student).filter(Student.id == principal["user_id"]).first()
    if expected_role == "counselor":
        return db.query(Counselor).filter(Counselor.id == principal["user_id"]).first()
    return None


# ---------------------------------------------------------------------------
# Origin / CORS / Proxy Helpers
# ---------------------------------------------------------------------------
def _trust_proxy_headers() -> bool:
    return os.environ.get("TRUST_PROXY_HEADERS", "false").strip().lower() == "true"


def get_allowed_origins() -> List[str]:
    raw = os.environ.get("ALLOWED_ORIGINS", "http://127.0.0.1:8000,http://localhost:8000")
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip() and o.strip() != "*"]
    return origins or ["http://127.0.0.1:8000", "http://localhost:8000"]


def get_allowed_origin_regex() -> Optional[str]:
    pattern = os.environ.get("ALLOWED_ORIGIN_REGEX", "").strip()
    if not pattern or pattern in (".*", "^.*$", "^.+$"):
        return None
    return pattern


def is_origin_allowed(
    origin: Optional[str],
    host_header: Optional[str] = None,
    forwarded_host: Optional[str] = None,
) -> bool:
    if not origin:
        # Non-browser clients (CLI/tests) may omit Origin header; auth token still required
        return True
    normalized = origin.strip().rstrip("/")
    if normalized in get_allowed_origins():
        return True
    origin_regex = get_allowed_origin_regex()
    if origin_regex:
        try:
            if re.fullmatch(origin_regex, normalized):
                return True
        except re.error:
            logger.warning("Invalid ALLOWED_ORIGIN_REGEX ignored.")
    # Allow exact same-host origin (and X-Forwarded-Host only when TRUST_PROXY_HEADERS=true)
    candidate_hosts = []
    if host_header:
        candidate_hosts.append(host_header.strip().lower())
    if forwarded_host and _trust_proxy_headers():
        candidate_hosts.append(forwarded_host.split(",")[0].strip().lower())
    for candidate in candidate_hosts:
        if normalized.lower() in (f"http://{candidate}", f"https://{candidate}"):
            return True
    return False


# ---------------------------------------------------------------------------
# Sliding-Window Rate Limiter (Thread-Safe In-Memory)
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self) -> None:
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, max_requests: int, window_seconds: int) -> Tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= max_requests:
                retry_after = max(1, int(window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            # Periodic cleanup to prevent unbounded memory growth
            if len(self._buckets) > 10_000:
                stale = [k for k, v in self._buckets.items() if not v or v[-1] <= cutoff]
                for k in stale:
                    del self._buckets[k]
            return True, 0

    def enforce(self, key: str, max_requests: int, window_seconds: int, detail: str = "Too many requests. Please try again later.") -> None:
        allowed, retry_after = self.check(key, max_requests, window_seconds)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )


rate_limiter = RateLimiter()


def get_client_ip(request: Request) -> str:
    if _trust_proxy_headers():
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            return cf_ip
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"
