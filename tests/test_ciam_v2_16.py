import os
import re
import sys
import hmac
import time
import hashlib
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import app, BLUEPRINT_FILES
from extensions import db, bcrypt
from models import User, CiamSetting, TransactionLog, LoginLog, PurchaseOrder
from utils import now_bangkok
from utils_ciam import (
    CIAM_FRAMEWORK_VERSION,
    create_login_challenge,
    verify_login_challenge,
    spoke_rate_limiter,
)


def _make_signed_challenge(ts_ms: int, secret_key: str) -> str:
    nonce = "deadbeef12345678"
    sig = hmac.new(str(secret_key).encode("utf-8"), f"{ts_ms}.{nonce}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{ts_ms}.{nonce}.{sig}"


def run_v216_tests():
    print("=" * 72)
    print("Running CIAM Spoke v2.16.0 Compliance & Regression Test Suite")
    print("=" * 72)

    assert CIAM_FRAMEWORK_VERSION == "2.16.0", f"Expected 2.16.0, got {CIAM_FRAMEWORK_VERSION}"

    created_usernames = []
    log_id_before = 0
    login_log_id_before = 0

    with app.app_context():
        last_tl = TransactionLog.query.order_by(TransactionLog.id.desc()).first()
        log_id_before = last_tl.id if last_tl else 0
        last_ll = LoginLog.query.order_by(LoginLog.id.desc()).first()
        login_log_id_before = last_ll.id if last_ll else 0

        ciam_setting = CiamSetting.query.first()
        assert ciam_setting is not None
        m2m_key = ciam_setting.api_key
        allowed_ips = [ip.strip() for ip in (ciam_setting.allowed_ips or "").replace("\n", ",").split(",") if ip.strip()]
        valid_origin_ip = allowed_ips[0] if (allowed_ips and allowed_ips[0] != "*") else "157.173.219.153"

        admin_user = User.query.filter_by(role="Administrator", status="active").first()
        assert admin_user is not None

        # Create temp Local Sale & Sale Admin users for RBAC and login checks
        ts_tag = int(time.time())
        sale_username = f"test_v216_sale_{ts_tag}"
        sale_admin_username = f"test_v216_sadmin_{ts_tag}"
        created_usernames.extend([sale_username, sale_admin_username])

        sale_u = User(
            username=sale_username,
            fullName="Test v2.16 Sale",
            password=bcrypt.generate_password_hash("Sale@Pass2026!").decode("utf-8"),
            role="Sale",
            status="active",
            use_ad_auth=False,
            must_change_password=False,
            password_changed_at=now_bangkok(),
            createdAt=now_bangkok(),
        )
        sadmin_u = User(
            username=sale_admin_username,
            fullName="Test v2.16 Sale Admin",
            password=bcrypt.generate_password_hash("Sale@Pass2026!").decode("utf-8"),
            role="Sale Admin",
            status="active",
            use_ad_auth=False,
            must_change_password=False,
            password_changed_at=now_bangkok(),
            createdAt=now_bangkok(),
        )
        db.session.add_all([sale_u, sadmin_u])
        db.session.commit()
        sale_u_id = sale_u.id
        sadmin_u_id = sadmin_u.id
        admin_u_id = admin_user.id

    try:
        client = app.test_client()
        secret_key = app.config["SECRET_KEY"]

        # ------------------------------------------------------------------
        # 1. Clock-Skew-Proof HMAC Login Challenge (Spec F.4 / F.5)
        # ------------------------------------------------------------------
        r_ch = client.get("/api/v1/auth/login-challenge")
        assert r_ch.status_code == 200
        assert "no-store" in (r_ch.headers.get("Cache-Control") or "")
        ch_json = r_ch.get_json()
        assert ch_json["min_elapsed_ms"] == 350
        assert len(ch_json["challenge_token"].split(".")) == 3
        print("[PASS] 1.1 GET /api/v1/auth/login-challenge returns Cache-Control: no-store & signed token")

        # Verify pure unit logic
        ok_fast, _, rsn_fast = verify_login_challenge(ch_json["challenge_token"], secret_key)
        assert not ok_fast and rsn_fast == "TOO_FAST"

        aged_token = _make_signed_challenge(int(time.time() * 1000) - 1000, secret_key)
        ok_good, delta_good, rsn_good = verify_login_challenge(aged_token, secret_key)
        assert ok_good and rsn_good == "OK" and delta_good >= 350

        expired_token = _make_signed_challenge(int(time.time() * 1000) - (25 * 3600 * 1000), secret_key)
        ok_exp, _, rsn_exp = verify_login_challenge(expired_token, secret_key)
        assert not ok_exp and rsn_exp == "EXPIRED_CHALLENGE"

        ok_bad, _, rsn_bad = verify_login_challenge("12345.abc.invalidsig", secret_key)
        assert not ok_bad and rsn_bad == "INVALID_SIGNATURE"
        print("[PASS] 1.2 create_login_challenge & verify_login_challenge handle TOO_FAST / OK / EXPIRED / INVALID_SIGNATURE")

        # HTTP POST /login with rapid challenge -> 400 + BOT_TIMING_VIOLATION
        spoke_rate_limiter.records.clear()
        r_too_fast = client.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={"username": sale_username, "password": "wrong", "login_challenge": ch_json["challenge_token"]},
        )
        assert r_too_fast.status_code == 400
        assert "X-Challenge-Expired" not in r_too_fast.headers

        # HTTP POST /login with expired challenge -> 400 + X-Challenge-Expired: 1
        r_expired = client.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={"username": sale_username, "password": "wrong", "login_challenge": expired_token},
        )
        assert r_expired.status_code == 400
        assert r_expired.headers.get("X-Challenge-Expired") == "1"

        # HTTP POST /login with tampered signature -> 400 + X-Challenge-Expired: 1
        r_bad_sig = client.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={"username": sale_username, "password": "wrong", "login_challenge": "1700000000000.aa.bb"},
        )
        assert r_bad_sig.status_code == 400
        assert r_bad_sig.headers.get("X-Challenge-Expired") == "1"

        # HTTP POST /login with Monotonic Fallback (< 350ms blocked, >= 350ms allowed)
        r_mono_fast = client.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={"username": sale_username, "password": "wrong", "client_elapsed_ms": 120},
        )
        assert r_mono_fast.status_code == 400

        r_mono_ok = client.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={"username": sale_username, "password": "Sale@Pass2026!", "client_elapsed_ms": 1500},
        )
        assert r_mono_ok.status_code == 200 and r_mono_ok.get_json()["success"] is True

        # HTTP POST /login with valid aged HMAC challenge -> 200
        client_valid = app.test_client()
        r_hmac_ok = client_valid.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={"username": sale_username, "password": "Sale@Pass2026!", "login_challenge": aged_token},
        )
        assert r_hmac_ok.status_code == 200 and r_hmac_ok.get_json()["success"] is True
        print("[PASS] 1.3 POST /login enforces HMAC Challenge, X-Challenge-Expired: 1, and Monotonic Fallback")

        # ------------------------------------------------------------------
        # 2. Password Manager Compatibility & Handshake Version 2.16.0
        # ------------------------------------------------------------------
        r_login_page = app.test_client().get("/login")
        assert r_login_page.status_code == 200
        html_login = r_login_page.get_data(as_text=True)
        assert 'autocomplete="username"' in html_login
        assert 'autocomplete="current-password"' in html_login
        assert "formRenderTs" not in html_login
        assert "X-Challenge-Expired" in html_login
        assert "/api/v1/auth/login-challenge" in html_login

        r_cfg = client.get("/api/auth/sso/config")
        assert r_cfg.status_code == 200
        assert r_cfg.get_json().get("framework_version") == "2.16.0"
        assert r_cfg.headers.get("X-CIAM-Framework-Version") == "2.16.0"

        r_dir = client.get(
            "/api/v1/directory/accounts",
            headers={"X-Management-API-Key": m2m_key, "X-CIAM-Origin-IP": valid_origin_ip},
        )
        assert r_dir.status_code == 200
        assert r_dir.get_json().get("framework_version") == "2.16.0"
        assert r_dir.headers.get("X-CIAM-Framework-Version") == "2.16.0"
        print("[PASS] 2.1 Password Manager attributes & framework_version 2.16.0 handshake verified")

        # ------------------------------------------------------------------
        # 3. System Blueprint RBAC, Content & Audit Trail (Spec 15.1 - 15.3)
        # ------------------------------------------------------------------
        # Sale & Sale Admin must receive 403 Forbidden
        for role_label, uid in [("Sale", sale_u_id), ("Sale Admin", sadmin_u_id)]:
            c_non_admin = app.test_client()
            with c_non_admin.session_transaction() as sess:
                sess["_user_id"] = str(uid)
                sess["_fresh"] = True
                sess["login_at"] = int(time.time())
                sess["last_activity_at"] = int(time.time())
            r_deny_view = c_non_admin.get("/api/v1/system/blueprint")
            r_deny_exp = c_non_admin.get("/api/v1/system/blueprint/export")
            assert r_deny_view.status_code == 403, f"{role_label} must get 403 on blueprint view"
            assert r_deny_exp.status_code == 403, f"{role_label} must get 403 on blueprint export"
        print("[PASS] 3.1 Non-admin roles (Sale, Sale Admin) blocked with 403 Forbidden on Blueprint APIs")

        # Administrator gets 200 with all 5 sections + Export .md + Audit Logs
        c_admin = app.test_client()
        with c_admin.session_transaction() as sess:
            sess["_user_id"] = str(admin_u_id)
            sess["_fresh"] = True
            sess["login_at"] = int(time.time())
            sess["last_activity_at"] = int(time.time())

        r_bp = c_admin.get("/api/v1/system/blueprint", headers={"X-Forwarded-For": "49.231.185.245"})
        assert r_bp.status_code == 200
        bp_data = r_bp.get_json()
        assert bp_data["success"] is True
        assert bp_data["framework_version"] == "2.16.0"
        assert len(bp_data["sections"]) == len(BLUEPRINT_FILES) == 5
        for sec in bp_data["sections"]:
            assert sec["line_count"] > 10 and sec["content"]
        assert any(sec["has_mermaid"] for sec in bp_data["sections"])

        r_bp_alias = c_admin.get("/api/system/blueprint", headers={"X-Forwarded-For": "49.231.185.245"})
        assert r_bp_alias.status_code == 200

        r_exp = c_admin.get("/api/v1/system/blueprint/export", headers={"X-Forwarded-For": "49.231.185.245"})
        assert r_exp.status_code == 200
        assert "QOL_SYSTEM_BLUEPRINT_" in (r_exp.headers.get("Content-Disposition") or "")
        exp_text = r_exp.get_data(as_text=True)
        assert "01-architecture.md" in exp_text and "05-decisions-and-gotchas.md" in exp_text

        with app.app_context():
            view_log = TransactionLog.query.filter(
                TransactionLog.id > log_id_before,
                TransactionLog.action == "VIEW_SYSTEM_BLUEPRINT",
            ).first()
            exp_log = TransactionLog.query.filter(
                TransactionLog.id > log_id_before,
                TransactionLog.action == "EXPORT_SYSTEM_BLUEPRINT",
            ).first()
            assert view_log is not None and view_log.ip_address == "49.231.185.245"
            assert exp_log is not None and exp_log.ip_address == "49.231.185.245"
        print("[PASS] 3.2 Admin Blueprint API & Export return 5 sections & log VIEW/EXPORT_SYSTEM_BLUEPRINT with real IP")

        # ------------------------------------------------------------------
        # 4. ISO 27001 Zero-Secrets Scan on docs/blueprint/*.md & AGENTS.md
        # ------------------------------------------------------------------
        bp_dir = Path(BASE_DIR) / "docs" / "blueprint"
        forbidden_literals = [
            "Wa@!0302",
            "8214911655:",
            "Z7wQp9L2Xn5R8vA3",
            "sec_qol_oauth_secret_2026",
            "your_production_secret_key_change_this_in_production",
            "a_very_secret_key_that_should_be_changed",
        ]
        for _, fname, _ in BLUEPRINT_FILES:
            fpath = bp_dir / fname
            assert fpath.is_file(), f"Missing blueprint file {fpath}"
            txt = fpath.read_text(encoding="utf-8")
            for literal in forbidden_literals:
                assert literal not in txt, f"Secret literal leaked in {fname}!"
            # Also ensure no telegram token pattern digits:alnum
            assert not re.search(r"\b\d{8,10}:[A-Za-z0-9_-]{25,}\b", txt), f"Token pattern found in {fname}"

        agents_txt = (Path(BASE_DIR) / "AGENTS.md").read_text(encoding="utf-8")
        assert "No Doc, No Done" in agents_txt and "docs/blueprint/*.md" in agents_txt
        print("[PASS] 4.1 Zero-Secrets scan passed across all 5 docs/blueprint/*.md files & AGENTS.md verified")

        # ------------------------------------------------------------------
        # 5. Core Business Regression Checks
        # ------------------------------------------------------------------
        for ep in ["/health", "/api/dashboard/stats", "/api/pos", "/api/customers", "/api/products", "/api/promotions"]:
            r_ep = c_admin.get(ep)
            assert r_ep.status_code == 200, f"Core endpoint {ep} failed: {r_ep.status_code}"

        with app.app_context():
            sample_po = PurchaseOrder.query.filter(PurchaseOrder.accessToken.isnot(None)).first()
            token = sample_po.accessToken if sample_po else None
        if token:
            r_portal = app.test_client().get(f"/p/{token}")
            assert r_portal.status_code == 200
        print("[PASS] 5.1 Core QT/Promotion/Dashboard/Customer Portal routes pass with zero regression")

        print("=" * 72)
        print("ALL CIAM v2.16.0 COMPLIANCE & REGRESSION TESTS PASSED!")
        print("=" * 72)

    finally:
        with app.app_context():
            try:
                spoke_rate_limiter.records.clear()
                TransactionLog.query.filter(TransactionLog.id > log_id_before).delete(synchronize_session=False)
                LoginLog.query.filter(LoginLog.id > login_log_id_before).delete(synchronize_session=False)
                if created_usernames:
                    users = User.query.filter(User.username.in_(created_usernames)).all()
                    uids = [u.id for u in users]
                    if uids:
                        LoginLog.query.filter(LoginLog.user_id.in_(uids)).delete(synchronize_session=False)
                        User.query.filter(User.id.in_(uids)).delete(synchronize_session=False)
                db.session.commit()
                print("[CLEANUP] Removed temporary v2.16.0 test users and logs cleanly.")
            except Exception as ce:
                db.session.rollback()
                print(f"[CLEANUP WARNING] {ce}")


if __name__ == "__main__":
    run_v216_tests()
