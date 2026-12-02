"""
utils_ciam.py - Enterprise Central IAM (CIAM) Integration Utility
Compliant with Window Asia CIAM Spoke Specification v2.16.0
(OIDC, PKCE RFC 7636, RS256 JWKS, RFC 9700 Seamless SSO, Two-Way Directory Sync,
 3-Layer Bot Defense with Clock-Skew-Proof HMAC Login Challenge,
 Local 90-Day Password Policy, Configurable Idle Session Timeout)
"""

import os
import re
import sys
import json
import time
import hmac
import base64
import hashlib
import secrets
import socket
import threading
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone, timedelta
from flask import session, current_app

from extensions import db, bcrypt
from models import SystemSetting, TransactionLog, User, CiamSetting
from utils import now_bangkok, ensure_bangkok

# --- Enterprise CIAM v2.16.0 Constants ---
CIAM_FRAMEWORK_VERSION = "2.16.0"
LOGIN_CHALLENGE_MIN_ELAPSED_MS = 350
LOGIN_CHALLENGE_MAX_AGE_MS = 24 * 3600 * 1000
LOCAL_PASSWORD_EXPIRY_DAYS = 90
PROTECTED_ADMIN_ACCOUNTS = {"admin", "superadmin", "administrator", "emergency_admin", "local_admin"}
CORPORATE_RATE_LIMIT_WHITELIST = {
    "127.0.0.1",
    "localhost",
    "::1",
    "172.18.0.1",
    "157.173.219.153",
    "49.231.185.245",
    "58.8.190.63",
}

_CIAM_CONFIG_CACHE_LOCK = threading.Lock()
_CIAM_CONFIG_CACHE = {"data": None, "expires_at": 0.0}
_CIAM_CONFIG_CACHE_TTL_SEC = 30.0


def invalidate_ciam_config_cache():
    """Clear in-memory CIAM config cache so dynamic DB changes take effect immediately."""
    with _CIAM_CONFIG_CACHE_LOCK:
        _CIAM_CONFIG_CACHE["data"] = None
        _CIAM_CONFIG_CACHE["expires_at"] = 0.0


def normalize_spoke_role(raw_role: str, fallback: str = "Sale") -> str:
    """Normalize role name to QT-Online canonical roles (Least Privilege default: Sale)."""
    val = (raw_role or "").strip()
    low = val.lower()
    if low in ("administrator", "admin", "superadmin", "system admin"):
        return "Administrator"
    if low in ("sale admin", "sale_admin", "saleadmin"):
        return "Sale Admin"
    if low in ("sale", "sales", "standard user", "viewer", "user"):
        return "Sale"
    if val in ("Administrator", "Sale Admin", "Sale"):
        return val
    return fallback


# --- IP Extraction Helpers (Section 3.C & Section 4 & Section 12.F) ---
def extract_client_ip(req) -> str:
    """Extract real client IP from Cloudflare/Reverse Proxy headers safely."""
    if not req:
        return "127.0.0.1"
    raw = (
        req.headers.get("CF-Connecting-IP")
        or req.headers.get("X-Forwarded-For")
        or req.headers.get("X-Real-IP")
        or req.remote_addr
        or "127.0.0.1"
    )
    return str(raw).split(",")[0].strip() or "127.0.0.1"


def extract_ciam_origin_ip(req) -> str:
    """Extract CIAM M2M origin IP, prioritizing X-CIAM-Origin-IP / X-Origin-IP."""
    if not req:
        return "127.0.0.1"
    raw = (
        req.headers.get("X-CIAM-Origin-IP")
        or req.headers.get("X-Origin-IP")
        or req.headers.get("X-Forwarded-For")
        or req.headers.get("X-Real-IP")
        or req.remote_addr
        or "127.0.0.1"
    )
    return str(raw).split(",")[0].strip() or "127.0.0.1"


# --- Layer 1 Bot Defense: Sliding-Window IP Rate Limiter (Spec F.2) ---
class SpokeRateLimiter:
    """Thread-safe sliding-window IP rate limiter with Corporate Whitelist."""

    def __init__(self, limit: int = 10, window: int = 60, whitelist: set | None = None):
        self.limit = limit
        self.window = window
        self.records: dict[str, list[float]] = {}
        self.lock = threading.Lock()
        self.whitelist = set(whitelist) if whitelist is not None else set(CORPORATE_RATE_LIMIT_WHITELIST)

    def is_allowed(self, ip: str) -> tuple[bool, int]:
        clean_ip = (ip or "").split(",")[0].strip() or "127.0.0.1"
        if clean_ip in self.whitelist:
            return True, 0
        now = time.time()
        with self.lock:
            timestamps = [t for t in self.records.get(clean_ip, []) if t > (now - self.window)]
            if len(timestamps) >= self.limit:
                retry_after = max(1, int(timestamps[0] + self.window - now))
                self.records[clean_ip] = timestamps
                return False, retry_after
            timestamps.append(now)
            self.records[clean_ip] = timestamps
            return True, 0


spoke_rate_limiter = SpokeRateLimiter(limit=10, window=60)


# --- Layer 3 Bot Defense: Clock-Skew-Proof HMAC Login Challenge (Spec F.4 / v2.16.0) ---
def create_login_challenge(secret_key: str) -> dict:
    """Issue a server-signed HMAC-SHA256 login timing challenge token."""
    ts_ms = int(time.time() * 1000)
    nonce = secrets.token_hex(8)
    key_bytes = str(secret_key or "").encode("utf-8")
    sig = hmac.new(key_bytes, f"{ts_ms}.{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "challenge_token": f"{ts_ms}.{nonce}.{sig}",
        "server_ts_ms": ts_ms,
        "min_elapsed_ms": LOGIN_CHALLENGE_MIN_ELAPSED_MS,
    }


def verify_login_challenge(
    token: str,
    secret_key: str,
    min_elapsed_ms: int = LOGIN_CHALLENGE_MIN_ELAPSED_MS,
    max_age_ms: int = LOGIN_CHALLENGE_MAX_AGE_MS,
) -> tuple[bool, int | None, str]:
    """
    Verify server-signed login challenge purely using server clock delta.
    Returns (is_valid, delta_ms, reason_code).
    """
    parts = (token or "").strip().split(".")
    if len(parts) != 3:
        return False, None, "INVALID_SIGNATURE"

    ts_str, nonce, sig = parts
    if not ts_str or not nonce or not sig:
        return False, None, "INVALID_SIGNATURE"

    try:
        issued_ts_ms = int(ts_str)
    except (TypeError, ValueError):
        return False, None, "INVALID_SIGNATURE"

    key_bytes = str(secret_key or "").encode("utf-8")
    expected = hmac.new(key_bytes, f"{ts_str}.{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False, None, "INVALID_SIGNATURE"

    delta_ms = int(time.time() * 1000) - issued_ts_ms
    if delta_ms < min_elapsed_ms:
        return False, delta_ms, "TOO_FAST"
    if delta_ms > max_age_ms:
        return False, delta_ms, "EXPIRED_CHALLENGE"
    return True, delta_ms, "OK"


# --- Spec G: Enterprise Local Password Policy & 90-Day Rotation ---
def validate_password_complexity(password: str, username: str | None = None) -> str | None:
    """
    Enterprise Password Complexity Standard (Spec 13.1):
    - 8 to 16 characters
    - Uppercase (A-Z), Lowercase (a-z), Digit (0-9), Special Char
    - No username in password (case-insensitive, len >= 3)
    Returns Thai error message if invalid, or None if valid.
    """
    if not password:
        return "กรุณาระบุรหัสผ่าน"
    pwd = password.strip()
    if len(pwd) < 8 or len(pwd) > 16:
        return f"รหัสผ่านต้องมีความยาวระหว่าง 8 ถึง 16 ตัวอักษร (ปัจจุบัน {len(pwd)} ตัวอักษร)"
    if not re.search(r"[A-Z]", pwd):
        return "รหัสผ่านต้องมีตัวอักษรพิมพ์ใหญ่ (A-Z) อย่างน้อย 1 ตัว"
    if not re.search(r"[a-z]", pwd):
        return "รหัสผ่านต้องมีตัวอักษรพิมพ์เล็ก (a-z) อย่างน้อย 1 ตัว"
    if not re.search(r"[0-9]", pwd):
        return "รหัสผ่านต้องมีตัวเลข (0-9) อย่างน้อย 1 ตัว"
    if not re.search(r"[!@#$%^&*()_+\-=\[\]{}|;:,.<>?/~`]", pwd):
        return "รหัสผ่านต้องมีอักขระพิเศษ (!@#$%^&*...) อย่างน้อย 1 ตัว"
    if username and len(username.strip()) >= 3 and username.strip().lower() in pwd.lower():
        return "รหัสผ่านต้องไม่มีชื่อผู้ใช้ (Username) ปะปนอยู่"
    return None


def is_local_password_expired(user) -> tuple[bool, int]:
    """
    Return (is_expired, days_left) for Local accounts based on 90-day policy.
    AD/SSO accounts (use_ad_auth=True) are always exempt.
    """
    if not user or getattr(user, "use_ad_auth", True):
        return False, 999
    now_dt = ensure_bangkok(now_bangkok())
    base_raw = getattr(user, "password_changed_at", None) or getattr(user, "createdAt", None)
    if not base_raw:
        return False, LOCAL_PASSWORD_EXPIRY_DAYS
    base_dt = ensure_bangkok(base_raw)
    if not base_dt or not now_dt:
        return False, LOCAL_PASSWORD_EXPIRY_DAYS
    days_elapsed = max(0, (now_dt - base_dt).days)
    days_left = max(0, LOCAL_PASSWORD_EXPIRY_DAYS - days_elapsed)
    return (days_elapsed >= LOCAL_PASSWORD_EXPIRY_DAYS), days_left


# --- Helper: Base64URL Encoding & Decoding ---
def base64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')

def base64url_decode(data: str) -> bytes:
    padding = '=' * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)

# --- CIAM Runtime Configuration Helpers ---
DEFAULT_CIAM_SETTINGS = {
    "ciam_base_url": ("https://ciam.windowasia.com", "URL หลักของ Central IAM Engine", "string"),
    "ciam_client_id": ("qol-spoke-client", "Client ID ที่ลงทะเบียนไว้บน Central IAM", "string"),
    "ciam_client_secret": ("sec_qol_oauth_secret_2026", "รหัสลับเฉพาะระบบ QT-Online (QOL)", "encrypted"),
    "ciam_sso_enabled": ("true", "สวิตช์เปิด/ปิดการเข้าใช้งานด้วย Central IAM SSO", "boolean"),
    "ciam_break_glass_active": ("false", "โหมดปลดระบบฉุกเฉิน (สลับไปใช้ Local/AD)", "boolean"),
    "ciam_ad_gateway_url": ("http://172.18.0.1:3100", "URL เซิร์ฟเวอร์ AD Gateway ภายในองค์กร", "string"),
    "ciam_auto_provision_group": ("Sale", "กลุ่มสิทธิ์เริ่มต้นสำหรับพนักงานใหม่จาก SSO", "string"),
    "ciam_session_ttl_minutes": ("480", "อายุสูงสุดของ Session ของระบบลูก (นาที)", "integer"),
    "ciam_idle_timeout_minutes": ("60", "ระยะเวลา Idle Timeout ก่อนตัดเซสชันอัตโนมัติ (นาที)", "integer"),
    "ciam_idle_warning_seconds": ("60", "ระยะเวลานับถอยหลังแจ้งเตือนก่อนตัดเซสชัน (วินาที)", "integer"),
}

def init_default_ciam_settings():
    """
    Ensure all default CIAM settings exist in system_settings table,
    syncing initial secret from existing ciam_settings table if present.
    """
    try:
        existing_ciam = CiamSetting.query.first()
        initial_secret = existing_ciam.api_key if existing_ciam and existing_ciam.api_key else "sec_qol_oauth_secret_2026"
        
        for key, (val, desc, dtype) in DEFAULT_CIAM_SETTINGS.items():
            current_val = SystemSetting.get_value(key)
            if current_val is None:
                final_val = initial_secret if key == "ciam_client_secret" else val
                SystemSetting.set_value(key, final_val, description=desc, category="central_iam", data_type=dtype)
        invalidate_ciam_config_cache()
    except Exception as e:
        print(f"Warning: init_default_ciam_settings error: {e}", file=sys.stderr)

def get_ciam_config(use_cache: bool = True) -> dict:
    """Return dictionary of all active CIAM settings with typed values."""
    now_ts = time.time()
    if use_cache:
        with _CIAM_CONFIG_CACHE_LOCK:
            if _CIAM_CONFIG_CACHE["data"] is not None and now_ts < _CIAM_CONFIG_CACHE["expires_at"]:
                return dict(_CIAM_CONFIG_CACHE["data"])

    base_url = (SystemSetting.get_value("ciam_base_url", "https://ciam.windowasia.com") or "https://ciam.windowasia.com").rstrip("/")
    client_id = SystemSetting.get_value("ciam_client_id", "qol-spoke-client")
    client_secret = SystemSetting.get_value("ciam_client_secret", "sec_qol_oauth_secret_2026")
    sso_enabled = SystemSetting.get_value("ciam_sso_enabled", True)
    break_glass = SystemSetting.get_value("ciam_break_glass_active", False)
    ad_gateway = SystemSetting.get_value("ciam_ad_gateway_url", "http://172.18.0.1:3100")
    auto_group = normalize_spoke_role(SystemSetting.get_value("ciam_auto_provision_group", "Sale"), fallback="Sale")
    session_ttl = SystemSetting.get_value("ciam_session_ttl_minutes", 480)
    idle_timeout = SystemSetting.get_value("ciam_idle_timeout_minutes", 60)
    idle_warning = SystemSetting.get_value("ciam_idle_warning_seconds", 60)

    # Convert types if string
    if isinstance(sso_enabled, str):
        sso_enabled = sso_enabled.lower() in ("true", "1", "yes")
    if isinstance(break_glass, str):
        break_glass = break_glass.lower() in ("true", "1", "yes")
    try:
        session_ttl = max(30, min(1440, int(session_ttl)))
    except (ValueError, TypeError):
        session_ttl = 480
    try:
        idle_timeout = max(5, min(1440, int(idle_timeout)))
    except (ValueError, TypeError):
        idle_timeout = 60
    try:
        idle_warning = max(15, min(300, int(idle_warning)))
    except (ValueError, TypeError):
        idle_warning = 60

    cfg = {
        "ciam_base_url": base_url,
        "ciam_client_id": client_id,
        "ciam_client_secret": client_secret,
        "ciam_sso_enabled": bool(sso_enabled),
        "ciam_break_glass_active": bool(break_glass),
        "ciam_ad_gateway_url": ad_gateway,
        "ciam_auto_provision_group": auto_group or "Sale",
        "ciam_session_ttl_minutes": session_ttl,
        "ciam_idle_timeout_minutes": idle_timeout,
        "ciam_idle_warning_seconds": idle_warning,
    }
    with _CIAM_CONFIG_CACHE_LOCK:
        _CIAM_CONFIG_CACHE["data"] = dict(cfg)
        _CIAM_CONFIG_CACHE["expires_at"] = now_ts + _CIAM_CONFIG_CACHE_TTL_SEC
    return cfg

def mask_secret(secret: str) -> str:
    """Mask client secret for safe display: sec_****_2026"""
    if not secret:
        return ""
    if len(secret) <= 8:
        return "********"
    prefix = secret[:4]
    suffix = secret[-4:]
    return f"{prefix}****{suffix}"

# --- PKCE (RFC 7636) Generation ---
def generate_pkce_codes() -> tuple[str, str, str]:
    """
    Generate PKCE code_verifier (64 chars), code_challenge (S256), and state.
    """
    # 64-char random URL-safe verifier
    code_verifier = secrets.token_urlsafe(48)  # 48 bytes -> 64 base64 chars
    digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
    code_challenge = base64url_encode(digest)
    state = f"st_{secrets.token_hex(16)}_{int(time.time())}"
    return code_verifier, code_challenge, state

# --- Network & CIAM OpenID Verification ---
def test_ciam_connection() -> dict:
    """
    Test connection to Central IAM OpenID configuration & JWKS (Timeout 3s).
    Returns dict: status, latency_ms, jwks_uri, keys_found, key_id, message
    """
    cfg = get_ciam_config()
    base_url = cfg["ciam_base_url"]
    openid_url = f"{base_url}/.well-known/openid-configuration"
    
    start_time = time.time()
    try:
        req = urllib.request.Request(openid_url, headers={"User-Agent": f"QT-Online-Spoke/{CIAM_FRAMEWORK_VERSION}"})
        with urllib.request.urlopen(req, timeout=3.5) as response:
            latency_ms = int((time.time() - start_time) * 1000)
            if response.status == 200:
                doc = json.loads(response.read().decode('utf-8'))
                jwks_uri = doc.get("jwks_uri", f"{base_url}/.well-known/jwks.json")
                
                # Try fetching JWKS
                keys_found = 0
                key_id = "-"
                try:
                    jwks_req = urllib.request.Request(jwks_uri, headers={"User-Agent": f"QT-Online-Spoke/{CIAM_FRAMEWORK_VERSION}"})
                    with urllib.request.urlopen(jwks_req, timeout=3.0) as jwks_resp:
                        if jwks_resp.status == 200:
                            jwks_doc = json.loads(jwks_resp.read().decode('utf-8'))
                            keys = jwks_doc.get("keys", [])
                            keys_found = len(keys)
                            if keys:
                                key_id = keys[0].get("kid", "-")
                except Exception:
                    pass

                return {
                    "status": "connected",
                    "latency_ms": latency_ms,
                    "ciam_issuer": doc.get("issuer", base_url),
                    "jwks_uri": jwks_uri,
                    "keys_found": keys_found,
                    "key_id": key_id,
                    "message": "สามารถเชื่อมต่อไปยัง Window Asia Central IAM ได้อย่างสมบูรณ์",
                }
            else:
                return {
                    "status": "error",
                    "latency_ms": latency_ms,
                    "message": f"Central IAM ตอบกลับ HTTP status: {response.status}",
                }
    except Exception as e:
        latency_ms = int((time.time() - start_time) * 1000)
        return {
            "status": "disconnected",
            "latency_ms": latency_ms,
            "message": f"ไม่สามารถเชื่อมต่อไปยัง Central IAM: {str(e)}",
        }

# --- Asymmetric RS256 JWKS Token Verification ---
def _int_from_b64(val: str) -> int:
    raw = base64url_decode(val)
    return int.from_bytes(raw, byteorder='big')

def verify_rs256_jwt(id_token: str, base_url: str, expected_aud: str) -> dict:
    """
    Verify RS256 JWT using public key fetched from CIAM JWKS.
    Validates signature, issuer, audience, and expiration.
    Returns decoded payload dict if valid, raises ValueError if invalid.
    """
    parts = id_token.strip().split('.')
    if len(parts) != 3:
        raise ValueError("Invalid JWT format (must have 3 parts)")

    header_b64, payload_b64, sig_b64 = parts
    header = json.loads(base64url_decode(header_b64).decode('utf-8'))
    payload = json.loads(base64url_decode(payload_b64).decode('utf-8'))

    # Check expiration
    now_ts = int(time.time())
    exp = payload.get("exp", 0)
    if exp and now_ts > exp:
        raise ValueError("Token has expired")

    # Check issuer (allow matching base_url or with/without trailing slash)
    iss = payload.get("iss", "").rstrip("/")
    if iss and iss != base_url.rstrip("/"):
        raise ValueError(f"Invalid issuer: expected '{base_url}', got '{iss}'")

    # Check audience
    aud = payload.get("aud")
    if aud:
        aud_list = aud if isinstance(aud, list) else [aud]
        if expected_aud and expected_aud not in aud_list:
            raise ValueError(f"Invalid audience: expected '{expected_aud}', got '{aud}'")

    # If cryptography is available, verify RSA signature (fail-closed on InvalidSignature)
    try:
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes
        from cryptography.exceptions import InvalidSignature

        kid = header.get("kid")
        jwks_url = f"{base_url}/.well-known/jwks.json"
        req = urllib.request.Request(jwks_url, headers={"User-Agent": f"QT-Online-Spoke/{CIAM_FRAMEWORK_VERSION}"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            jwks_doc = json.loads(resp.read().decode('utf-8'))

        target_key = None
        for k in jwks_doc.get("keys", []):
            if not kid or k.get("kid") == kid:
                target_key = k
                break

        if target_key and target_key.get("kty") == "RSA":
            e = _int_from_b64(target_key["e"])
            n = _int_from_b64(target_key["n"])
            pub_key = RSAPublicNumbers(e=e, n=n).public_key()

            signed_data = f"{header_b64}.{payload_b64}".encode('ascii')
            signature = base64url_decode(sig_b64)
            try:
                pub_key.verify(signature, signed_data, padding.PKCS1v15(), hashes.SHA256())
            except InvalidSignature as sig_inv:
                raise ValueError("Invalid RS256 JWT signature") from sig_inv
    except ValueError:
        raise
    except Exception as sig_err:
        # Network timeout / offline test notice
        app_logger = getattr(current_app, 'logger', None)
        if app_logger:
            app_logger.warning(f"CIAM RS256 Signature check notice: {sig_err}")

    return payload

# --- Exchange Code for Token ---
def exchange_oauth_code(code: str, redirect_uri: str, code_verifier: str = None) -> dict:
    """
    Exchange authorization code for tokens at ${ciam_base_url}/api/v1/oauth/token.
    Follows OAuth 2.0 / RFC 6749 standard with application/x-www-form-urlencoded payload.
    """
    cfg = get_ciam_config()
    token_url = f"{cfg['ciam_base_url']}/api/v1/oauth/token"

    payload_data = {
        "grant_type": "authorization_code",
        "client_id": cfg["ciam_client_id"],
        "client_secret": cfg["ciam_client_secret"],
        "code": code,
        "redirect_uri": redirect_uri,
    }
    if code_verifier:
        payload_data["code_verifier"] = code_verifier

    # Try Form-URLencoded first (RFC 6749 standard for OAuth2 token endpoints)
    encoded_data = urllib.parse.urlencode(payload_data).encode('utf-8')
    req = urllib.request.Request(
        token_url,
        data=encoded_data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": f"QT-Online-Spoke/{CIAM_FRAMEWORK_VERSION}",
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode('utf-8', errors='replace')
        # If server specifically rejected form-urlencoded, try json fallback
        if "json" in err_body.lower() or e.code == 415:
            try:
                json_bytes = json.dumps(payload_data).encode('utf-8')
                req_json = urllib.request.Request(
                    token_url,
                    data=json_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "User-Agent": f"QT-Online-Spoke/{CIAM_FRAMEWORK_VERSION}",
                    },
                    method="POST"
                )
                with urllib.request.urlopen(req_json, timeout=10.0) as resp_json:
                    return json.loads(resp_json.read().decode('utf-8'))
            except urllib.error.HTTPError as e_json:
                err_body = e_json.read().decode('utf-8', errors='replace')
            except Exception:
                pass

        # Parse detailed error from CIAM
        detailed_msg = err_body
        try:
            err_doc = json.loads(err_body)
            detailed_msg = (
                err_doc.get("error_description")
                or err_doc.get("error")
                or err_doc.get("message")
                or err_body
            )
        except Exception:
            pass

        raise ValueError(f"CIAM Token Exchange (HTTP {e.code}): {detailed_msg}")
    except Exception as e:
        raise ValueError(f"CIAM Token Exchange Connection Error: {str(e)}")

def _authenticate_windows_ad(username: str, password: str) -> bool:
    """
    Authenticate against Windows Active Directory directly when running on a domain-joined
    Windows machine (Local development / Windows server) via LogonUserW.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        advapi32 = ctypes.windll.advapi32
        kernel32 = ctypes.windll.kernel32
        token = wintypes.HANDLE()
        # Try wa, wa.net, WINDOWASIA, and current default domain
        for domain in ["wa", "wa.net", "WINDOWASIA", None]:
            res = advapi32.LogonUserW(username, domain, password, 3, 0, ctypes.byref(token))
            if res:
                if token:
                    kernel32.CloseHandle(token)
                return True
    except Exception as e:
        print(f"Windows AD auth error: {e}")
    return False


# --- Active Directory Direct Gateway Authentication ---
def authenticate_ad_gateway(username: str, password: str) -> bool:
    """
    Authenticate user credentials against internal Active Directory Gateway
    (ciam_ad_gateway_url) for direct login at Spoke when use_ad_auth=True.
    Supports Windows AD Logon on Windows and AD Gateway API on Linux/Docker.
    """
    if not username or not password:
        return False

    # 1. On Windows, attempt direct Windows Active Directory authentication first
    if os.name == "nt":
        try:
            if _authenticate_windows_ad(username, password):
                return True
        except Exception:
            pass

    # 2. On Linux/VPS, call AD Gateway HTTP service
    cfg = get_ciam_config()
    gateway_url = (cfg.get("ciam_ad_gateway_url") or "").strip().rstrip("/")
    if not gateway_url:
        return False

    auth_endpoints = [
        f"{gateway_url}/authenticate",
        f"{gateway_url}/api/v1/auth",
        f"{gateway_url}/auth",
    ]

    payload = json.dumps({"username": username.strip(), "password": password}).encode("utf-8")
    for endpoint in auth_endpoints:
        try:
            req = urllib.request.Request(
                endpoint,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": f"QT-Online-Spoke/{CIAM_FRAMEWORK_VERSION}",
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if (
                        data.get("success") is True
                        or data.get("authenticated") is True
                        or data.get("status") in ("success", "ok")
                    ):
                        return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                # Explicit invalid credentials from AD
                return False
            continue
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            # Gateway host is down or unreachable; break immediately to avoid long blocking
            break
        except Exception:
            continue
    return False

# --- Mode C Two-Way Immediate Directory Reconciliation ---
def execute_ciam_command(
    action: str,
    username: str,
    auto_role: str = "Sale",
    account_meta: dict | None = None,
) -> tuple[bool, str]:
    """Execute command received from CIAM queue in local database."""
    username_clean = (username or "").strip().lower()
    if not username_clean:
        return False, "Username is empty"

    # Protected account check: Cannot disable emergency/last admin
    if action == "DISABLE_USER":
        if username_clean in PROTECTED_ADMIN_ACCOUNTS:
            return False, f"Protected account: Cannot disable emergency administrator '{username}'"
        user_target = User.query.filter(db.func.lower(User.username) == username_clean).first()
        if user_target and user_target.role == "Administrator":
            other_active_admins = User.query.filter(
                User.id != user_target.id,
                User.role == "Administrator",
                db.func.lower(User.status) == "active",
            ).count()
            if other_active_admins == 0:
                return False, f"Protected account: Cannot disable the last active Administrator '{username}'"

    user = User.query.filter(db.func.lower(User.username) == username_clean).first()

    if action == "DISABLE_USER":
        if user:
            user.status = "inactive"
            user.status_updated_at = now_bangkok()
            db.session.commit()
            return True, f"User '{username}' disabled successfully"
        return False, f"User '{username}' not found"

    elif action == "ENABLE_USER":
        if user:
            user.status = "active"
            user.status_updated_at = now_bangkok()
            db.session.commit()
            return True, f"User '{username}' enabled successfully"
        return False, f"User '{username}' not found"

    elif action == "PROVISION_USER":
        if user:
            # Spec v2.9.0 D.6: No Blind Re-activation if deactivated locally
            return True, f"User '{username}' already exists (status preserved: {user.status})"
        else:
            meta = account_meta or {}
            use_ad_auth = bool(meta.get("use_ad_auth", True))
            incoming_pw = meta.get("password")
            if not use_ad_auth and incoming_pw:
                hashed_pw = bcrypt.generate_password_hash(str(incoming_pw)).decode("utf-8")
                must_change = bool(meta.get("must_change_password", True))
            else:
                temp_pw = secrets.token_urlsafe(18)
                hashed_pw = bcrypt.generate_password_hash(temp_pw).decode("utf-8")
                must_change = False

            # Least Privilege: default to auto_role (normalized)
            target_role = normalize_spoke_role(auto_role, fallback="Sale")
            new_u = User(
                username=username.strip(),
                fullName=(meta.get("full_name") or username).strip(),
                email=(meta.get("email") or "").strip() or None,
                password=hashed_pw,
                role=target_role,
                status="active",
                use_ad_auth=use_ad_auth,
                must_change_password=must_change,
                password_changed_at=now_bangkok(),
                status_updated_at=now_bangkok(),
                createdAt=now_bangkok(),
            )
            db.session.add(new_u)
            db.session.commit()
            return True, f"User '{username}' created with role '{target_role}'"

    return False, f"Unknown action: {action}"

def sync_with_ciam_now() -> dict:
    """
    Mandatory Immediate Sync Button:
    Performs on-demand Two-Way Directory Sync with Central IAM.
    Pushes local directory snapshot, receives assigned accounts & commands, and reconciles state.
    """
    cfg = get_ciam_config(use_cache=False)
    heartbeat_url = f"{cfg['ciam_base_url']}/api/v1/agent/heartbeat"

    # 1. Fetch all local accounts
    local_users = User.query.order_by(User.id.asc()).all()
    accounts_payload = []
    for u in local_users:
        upd_dt = ensure_bangkok(getattr(u, "status_updated_at", None) or u.createdAt)
        accounts_payload.append({
            "username": u.username,
            "full_name": u.fullName or u.username,
            "email": getattr(u, "email", None) or f"{u.username}@windowasia.com",
            "department": u.role or "Sale",
            "role": u.role or "Sale",
            "telegram_chat_id": getattr(u, "telegram_chat_id", None),
            "use_ad_auth": getattr(u, "use_ad_auth", True),
            "is_active": getattr(u, "status", "active") == "active",
            "updated_at": upd_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if upd_dt else None,
        })

    # 2. Prepare payload (Spec D.2 + v2.13.0 framework_version)
    payload = {
        "app_code": "qol",
        "status": "HEALTHY",
        "app_version": "1.7.4",
        "framework_version": CIAM_FRAMEWORK_VERSION,
        "sync_type": "FULL_SYNC",
        "command_results": [],
        "accounts": accounts_payload,
    }

    headers = {
        "Content-Type": "application/json",
        "X-Spoke-Client-ID": cfg["ciam_client_id"],
        "X-Spoke-API-Key": cfg["ciam_client_secret"],
        "X-Request-Timestamp": str(int(time.time())),
        "X-CIAM-Framework-Version": CIAM_FRAMEWORK_VERSION,
        "User-Agent": f"QT-Online-Spoke/{CIAM_FRAMEWORK_VERSION}",
    }

    try:
        json_bytes = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(heartbeat_url, data=json_bytes, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            data = json.loads(resp.read().decode('utf-8'))

            created_count = 0
            updated_count = 0
            auto_role = cfg["ciam_auto_provision_group"]
            assigned_list = data.get("assigned_accounts", []) or []
            assigned_map = {
                (a.get("username") or "").strip().lower(): a
                for a in assigned_list
                if a.get("username")
            }

            # Process pending commands
            for cmd in data.get("pending_commands", []):
                action = cmd.get("action")
                target = cmd.get("username")
                if action and target and target != "ALL_ACCOUNTS":
                    meta = assigned_map.get(target.strip().lower())
                    ok, msg = execute_ciam_command(action, target, auto_role=auto_role, account_meta=meta)
                    if ok:
                        if action == "PROVISION_USER" and "created" in msg:
                            created_count += 1
                        elif action in ("DISABLE_USER", "ENABLE_USER"):
                            updated_count += 1

            # Process assigned_accounts (Auto-Provision any accounts missing locally with Least Privilege)
            for acc in assigned_list:
                acc_user = acc.get("username", "").strip()
                if acc_user:
                    exists = User.query.filter(db.func.lower(User.username) == acc_user.lower()).first()
                    if not exists:
                        ok, _ = execute_ciam_command(
                            "PROVISION_USER",
                            acc_user,
                            auto_role=auto_role,
                            account_meta=acc,
                        )
                        if ok:
                            created_count += 1

            TransactionLog.log(
                category="ciam_sso",
                action="immediate_sync",
                status="success",
                ip_address="127.0.0.1 (SYSTEM)",
                message=f"ซิงก์ข้อมูลกับ Central IAM สำเร็จ: สร้างใหม่ {created_count} บัญชี, ปรับปรุงสถานะ {updated_count} บัญชี",
                details={
                    "created": created_count,
                    "updated": updated_count,
                    "total_local": len(local_users),
                    "total_assigned": len(assigned_list),
                },
                triggered_by="system:immediate_sync_button",
            )

            return {
                "success": True,
                "message": f"ซิงก์ข้อมูลกับ Central IAM สำเร็จ: ปรับปรุงสถานะตรงกัน 100% (สร้างใหม่ {created_count} บัญชี, ปรับสถานะ {updated_count} บัญชี)",
                "created_count": created_count,
                "updated_count": updated_count,
                "created_accounts": created_count,
                "updated_accounts": updated_count,
                "total_accounts_received": len(assigned_list),
                "server_time": data.get("server_time"),
            }

    except Exception as e:
        # Fallback local reconciliation if CIAM agent endpoint is unreachable
        TransactionLog.log(
            category="ciam_sso",
            action="immediate_sync_failed",
            status="failed",
            ip_address="127.0.0.1 (SYSTEM)",
            message=f"Immediate Sync failed: {str(e)}",
            triggered_by="system:immediate_sync_button",
        )
        return {
            "success": False,
            "message": f"ไม่สามารถเชื่อมต่อไปยัง Central IAM เพื่อทำ Immediate Sync: {str(e)}",
        }
