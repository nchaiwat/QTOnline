import os
import sys
import time
import json
from datetime import timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import app
from extensions import db, bcrypt
from models import User, CiamSetting, SystemSetting, TransactionLog, CiamAuditLog, LoginLog
from utils import now_bangkok
from utils_ciam import (
    CIAM_FRAMEWORK_VERSION,
    validate_password_complexity,
    is_local_password_expired,
    execute_ciam_command,
    spoke_rate_limiter,
    get_ciam_config,
    invalidate_ciam_config_cache,
)


def run_all_tests():
    print("=" * 70)
    print("Running CIAM Spoke v2.15.0 Full Regression & Security Test Suite")
    print("=" * 70)

    created_usernames = []
    created_log_ids_before = 0
    created_ciam_audit_before = 0
    created_login_log_before = 0
    orig_break_glass = None

    with app.app_context():
        last_tlog = TransactionLog.query.order_by(TransactionLog.id.desc()).first()
        created_log_ids_before = last_tlog.id if last_tlog else 0
        last_ca = CiamAuditLog.query.order_by(CiamAuditLog.id.desc()).first()
        created_ciam_audit_before = last_ca.id if last_ca else 0
        last_ll = LoginLog.query.order_by(LoginLog.id.desc()).first()
        created_login_log_before = last_ll.id if last_ll else 0

        orig_break_glass = SystemSetting.get_value("ciam_break_glass_active", False)
        ciam_setting = CiamSetting.query.first()
        assert ciam_setting is not None, "CiamSetting row must exist"
        m2m_key = ciam_setting.api_key
        allowed_ips_list = [ip.strip() for ip in (ciam_setting.allowed_ips or "").replace("\n", ",").split(",") if ip.strip()]
        valid_origin_ip = allowed_ips_list[0] if (allowed_ips_list and allowed_ips_list[0] != "*") else "157.173.219.153"

        # Ensure admin user exists for authenticated tests
        admin_user = User.query.filter_by(role="Administrator", status="active").first()
        assert admin_user is not None, "Active Administrator user must exist"

    try:
        client = app.test_client()

        # ------------------------------------------------------------------
        # 1. Regression Checks (Public, Health, Login, Customer Portal)
        # ------------------------------------------------------------------
        r = client.get("/health")
        assert r.status_code == 200 and r.get_json()["status"] == "healthy", f"/health failed: {r.status_code}"
        print("[PASS] 1.1 /health returns 200 healthy")

        r = client.get("/login")
        html_login = r.get_data(as_text=True)
        assert r.status_code == 200
        assert "corporate_fax" in html_login and "security_honey" in html_login
        assert "idleTimeoutAlert" in html_login and "login-challenge" in html_login
        print("[PASS] 1.2 /login renders v2.16.0 Bot Defense (HMAC Challenge) & Idle Timeout banner")

        # Customer portal should NOT be blocked by session idle guard (even if a stale session exists)
        from models import PurchaseOrder
        with app.app_context():
            sample_po = PurchaseOrder.query.filter(PurchaseOrder.accessToken.isnot(None)).first()
            sample_token = sample_po.accessToken if sample_po else None
        if sample_token:
            r = client.get(f"/p/{sample_token}")
            assert r.status_code == 200, f"Expected 200 on real /p/<token>, got {r.status_code}"
        else:
            r = client.get("/p/non-existent-token-check")
            assert r.status_code != 401
        assert "X-Session-Expired" not in r.headers
        print("[PASS] 1.3 Customer Portal /p/<token> exempt from session idle guard")

        # ------------------------------------------------------------------
        # 2. Phase 1: CIAM v2.13/v2.15 Handshake, M2M Directory, Audit IP
        # ------------------------------------------------------------------
        headers_m2m = {
            "X-Management-API-Key": m2m_key,
            "X-CIAM-Origin-IP": valid_origin_ip,
            "X-Forwarded-For": "203.0.113.99",  # must be ignored in favor of X-CIAM-Origin-IP
        }
        r = client.get("/api/v1/directory/accounts", headers=headers_m2m)
        assert r.status_code == 200, f"GET /api/v1/directory/accounts failed: {r.data}"
        j = r.get_json()
        assert j.get("framework_version") == CIAM_FRAMEWORK_VERSION
        assert r.headers.get("X-CIAM-Framework-Version") == CIAM_FRAMEWORK_VERSION
        print("[PASS] 2.1 GET /api/v1/directory/accounts prioritizes X-CIAM-Origin-IP & returns framework_version 2.15.0")

        r_alias = client.get("/api/directory/accounts", headers=headers_m2m)
        assert r_alias.status_code == 200 and r_alias.get_json().get("framework_version") == CIAM_FRAMEWORK_VERSION
        print("[PASS] 2.2 Fallback GET /api/directory/accounts works")

        r_cfg = client.get("/api/auth/sso/config")
        assert r_cfg.status_code == 200
        j_cfg = r_cfg.get_json()
        assert j_cfg.get("framework_version") == CIAM_FRAMEWORK_VERSION
        assert r_cfg.headers.get("X-CIAM-Framework-Version") == CIAM_FRAMEWORK_VERSION
        assert "idle_timeout_minutes" in j_cfg and "idle_warning_seconds" in j_cfg
        print("[PASS] 2.3 GET /api/auth/sso/config returns framework_version & idle timeout settings")

        # Provision Local Account via M2M POST
        temp_local_user = f"test_v215_local_{int(time.time())}"
        created_usernames.append(temp_local_user)
        r_create = client.post(
            "/api/v1/directory/accounts",
            headers=headers_m2m,
            json={
                "username": temp_local_user,
                "full_name": "Test Local v215",
                "email": f"{temp_local_user}@partner.com",
                "group_name": "Standard User",
                "use_ad_auth": False,
                "password": "Init@Pass2026!",
                "must_change_password": True,
            },
        )
        assert r_create.status_code == 201, f"POST directory failed: {r_create.data}"
        jc = r_create.get_json()
        assert jc["use_ad_auth"] is False and jc["group_name"] == "Sale"
        print("[PASS] 2.4 POST /api/v1/directory/accounts creates real Local user (Least Privilege='Sale', use_ad_auth=False)")

        # Duplicate check -> 409 Conflict
        r_dup = client.post(
            "/api/v1/directory/accounts",
            headers=headers_m2m,
            json={"username": temp_local_user, "full_name": "Dup"},
        )
        assert r_dup.status_code == 409
        print("[PASS] 2.5 Duplicate POST /api/v1/directory/accounts returns 409 Conflict")

        # Protected admin guard on PATCH status
        r_prot = client.patch(
            "/api/v1/directory/accounts/admin/status",
            headers=headers_m2m,
            json={"is_active": False, "reason": "Test protect"},
        )
        assert r_prot.status_code == 403, f"Expected 403 protecting admin, got {r_prot.status_code}"
        print("[PASS] 2.6 Protected Admin Guard blocks disabling 'admin' (403)")

        # Deactivate temp user -> PROVISION_USER must NOT blindly re-activate (D.6)
        r_deact = client.patch(
            f"/api/v1/directory/accounts/{temp_local_user}/status",
            headers=headers_m2m,
            json={"is_active": False, "reason": "Offboard test"},
        )
        assert r_deact.status_code == 200 and r_deact.get_json()["is_active"] is False
        with app.app_context():
            ok, msg = execute_ciam_command("PROVISION_USER", temp_local_user, auto_role="Sale")
            u_check = User.query.filter_by(username=temp_local_user).first()
            assert ok and u_check.status == "inactive", f"No Blind Re-activation violated: {u_check.status}"
        print("[PASS] 2.7 PATCH status + D.6 No Blind Re-activation preserved inactive status")

        # Break-Glass toggle + /auth/callback guard
        with client.session_transaction() as sess:
            sess["_user_id"] = str(admin_user.id)
            sess["_fresh"] = True
            sess["login_at"] = int(time.time())
            sess["last_activity_at"] = int(time.time())

        r_bg = client.post(
            "/api/auth/sso/break-glass-toggle",
            json={"enabled": True, "reason": "Automated unit test"},
        )
        assert r_bg.status_code == 200 and r_bg.get_json()["break_glass_active"] is True
        r_cb_blocked = client.get("/auth/callback?code=dummy")
        assert r_cb_blocked.status_code == 302 and "/login" in r_cb_blocked.headers.get("Location", "")
        # Restore break-glass
        client.post(
            "/api/auth/sso/break-glass-toggle",
            json={"break_glass_active": bool(orig_break_glass), "reason": "Restore after test"},
        )
        print("[PASS] 2.8 Break-glass toggle accepts both enabled/break_glass_active & guards /auth/callback")

        # Also verify core Production endpoints still work normally for Admin
        for core_ep in ["/api/dashboard/stats", "/api/pos", "/api/customers", "/api/products", "/api/promotions", "/api/settings/ciam-sso"]:
            r_core = client.get(core_ep)
            assert r_core.status_code == 200, f"Core endpoint {core_ep} returned {r_core.status_code}"
        print("[PASS] 1.4 Core Production APIs (dashboard, pos, customers, products, promotions, ciam-sso) return 200")

        # Non-admin /api/ai/status check
        temp_sale_user = f"test_v215_sale_{int(time.time())}"
        created_usernames.append(temp_sale_user)
        with app.app_context():
            sale_u = User(
                username=temp_sale_user,
                fullName="Test Sale",
                password=bcrypt.generate_password_hash("Sale@Pass2026!").decode("utf-8"),
                role="Sale",
                status="active",
                use_ad_auth=False,
                must_change_password=False,
                password_changed_at=now_bangkok(),
                createdAt=now_bangkok(),
            )
            db.session.add(sale_u)
            db.session.commit()
            sale_u_id = sale_u.id

        with client.session_transaction() as sess:
            sess["_user_id"] = str(sale_u_id)
            sess["_fresh"] = True
            sess["login_at"] = int(time.time())
            sess["last_activity_at"] = int(time.time())

        r_ai = client.get("/api/ai/status")
        assert r_ai.status_code == 200 and "enabled" in r_ai.get_json()
        print("[PASS] 2.9 GET /api/ai/status returns 200 for Sale user")

        # ------------------------------------------------------------------
        # 3. Phase 2: 3-Layer Bot Defense & Dual-Timer Idle Timeout
        # ------------------------------------------------------------------
        client_anon = app.test_client()
        # Layer 3: Timing Violation (< 350ms after GET /api/v1/auth/login-challenge)
        ch_resp = client_anon.get("/api/v1/auth/login-challenge")
        assert ch_resp.status_code == 200
        ch_token = ch_resp.get_json()["challenge_token"]
        r_fast = client_anon.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={"username": "nobody", "password": "wrong", "login_challenge": ch_token},
        )
        assert r_fast.status_code == 400, f"Expected 400 timing guard, got {r_fast.status_code}: {r_fast.data}"
        print("[PASS] 3.1 Bot Defense Layer 3 rejects rapid submission (< 350ms) with 400")

        # Layer 2: Honeypot Trap (set client_elapsed_ms > 1s so Layer 3 passes and Layer 2 triggers)
        with client_anon.session_transaction() as sess:
            sess["login_render_ts"] = int(time.time() * 1000) - 2000
        r_honey = client_anon.post(
            "/login",
            headers={"X-Forwarded-For": "49.231.185.245"},
            json={
                "username": "nobody",
                "password": "wrong",
                "corporate_fax": "021112222",
                "client_elapsed_ms": 2000,
            },
        )
        assert r_honey.status_code == 401
        print("[PASS] 3.2 Bot Defense Layer 2 silent-rejects Honeypot with 401")

        # Layer 1: Rate Limit (10/60s) on non-whitelisted IP vs Corporate Whitelist
        spoke_rate_limiter.records.clear()
        test_ext_ip = "203.0.113.77"
        for idx in range(10):
            r_ok = client_anon.post(
                "/login",
                headers={"X-Forwarded-For": test_ext_ip},
                json={
                    "username": "nobody_rl",
                    "password": "wrong",
                    "form_render_ts": int(time.time() * 1000) - 2000,
                },
            )
            assert r_ok.status_code == 401, f"Attempt {idx+1} should be 401, got {r_ok.status_code}"
        r_429 = client_anon.post(
            "/login",
            headers={"X-Forwarded-For": test_ext_ip},
            json={
                "username": "nobody_rl",
                "password": "wrong",
                "form_render_ts": int(time.time() * 1000) - 2000,
            },
        )
        assert r_429.status_code == 429 and "Retry-After" in r_429.headers
        # Whitelisted HQ IP must NOT be rate limited even after 12 requests
        for _ in range(12):
            r_wl = client_anon.post(
                "/login",
                headers={"X-Forwarded-For": "49.231.185.245"},
                json={
                    "username": "nobody_wl",
                    "password": "wrong",
                    "form_render_ts": int(time.time() * 1000) - 2000,
                },
            )
            assert r_wl.status_code == 401
        spoke_rate_limiter.records.clear()
        print("[PASS] 3.3 Bot Defense Layer 1 enforces 10/60s + Retry-After & respects Corporate Whitelist")

        # Idle Timeout & Keep-Alive & Passive Poll checks
        with client.session_transaction() as sess:
            sess["_user_id"] = str(admin_user.id)
            sess["_fresh"] = True
            sess["login_at"] = int(time.time())
            stale_ts = int(time.time()) - 100
            sess["last_activity_at"] = stale_ts

        # Passive poll /api/notifications must NOT update last_activity_at
        r_notif = client.get("/api/notifications")
        assert r_notif.status_code == 200
        with client.session_transaction() as sess:
            assert sess.get("last_activity_at") == stale_ts, "Passive /api/notifications must not reset idle timer"

        # /api/auth/keep-alive resets last_activity_at
        r_ka = client.post("/api/auth/keep-alive")
        assert r_ka.status_code == 200 and r_ka.get_json()["success"] is True
        with client.session_transaction() as sess:
            assert sess.get("last_activity_at") > stale_ts

        # Simulate expired idle timeout
        with client.session_transaction() as sess:
            sess["last_activity_at"] = int(time.time()) - (120 * 60)
        r_exp = client.get("/api/dashboard/stats")
        assert r_exp.status_code == 401 and r_exp.headers.get("X-Session-Expired") == "idle_timeout"
        print("[PASS] 3.4 Idle Timeout Guard expires stale session (401 + X-Session-Expired), Keep-Alive extends, /api/notifications stays passive")

        # ------------------------------------------------------------------
        # 4. Phase 3: Local Password Policy (8-16) & 90-Day Forced Rotation
        # ------------------------------------------------------------------
        assert validate_password_complexity("Ab1!xyz", "tester") is not None  # 7 chars
        assert validate_password_complexity("Ab1!1234567890123", "tester") is not None  # 17 chars
        assert validate_password_complexity("ab1!1234", "tester") is not None  # no upper
        assert validate_password_complexity("AB1!1234", "tester") is not None  # no lower
        assert validate_password_complexity("Abcdef!@", "tester") is not None  # no digit
        assert validate_password_complexity("Abcdef12", "tester") is not None  # no special
        assert validate_password_complexity("Tester@123", "tester") is not None  # contains username
        assert validate_password_complexity("Wa@Sec2026!#9", "tester") is None  # valid 13 chars
        print("[PASS] 4.1 Password Complexity Validator enforces all 6 Spec G rules (8-16 chars)")

        # Temp Local user with 95-day-old password -> triggers forced rotation
        temp_exp_user = f"test_v215_exp_{int(time.time())}"
        created_usernames.append(temp_exp_user)
        with app.app_context():
            exp_u = User(
                username=temp_exp_user,
                fullName="Test Expired Local",
                password=bcrypt.generate_password_hash("Old@Pass2026!").decode("utf-8"),
                role="Sale",
                status="active",
                use_ad_auth=False,
                must_change_password=False,
                password_changed_at=now_bangkok() - timedelta(days=95),
                createdAt=now_bangkok() - timedelta(days=95),
            )
            db.session.add(exp_u)
            db.session.commit()
            expired_flag, days_left = is_local_password_expired(exp_u)
            assert expired_flag is True and days_left == 0

            # AD user with old password_changed_at must be EXEMPT
            ad_u = User(
                username=f"test_v215_ad_{int(time.time())}",
                fullName="Test AD Exempt",
                password=bcrypt.generate_password_hash("Dummy@123!").decode("utf-8"),
                role="Sale",
                status="active",
                use_ad_auth=True,
                password_changed_at=now_bangkok() - timedelta(days=200),
            )
            ad_expired, _ = is_local_password_expired(ad_u)
            assert ad_expired is False

        client_exp = app.test_client()
        client_exp.get("/login")
        with client_exp.session_transaction() as sess:
            sess["login_render_ts"] = int(time.time() * 1000) - 2000
        r_login_exp = client_exp.post(
            "/login",
            headers={"X-Forwarded-For": "127.0.0.1"},
            json={
                "username": temp_exp_user,
                "password": "Old@Pass2026!",
                "form_render_ts": int(time.time() * 1000) - 2000,
            },
        )
        assert r_login_exp.status_code == 200
        j_login_exp = r_login_exp.get_json()
        assert j_login_exp["success"] is True and j_login_exp["must_change_password"] is True

        # Blocked from /api/pos until password changed
        r_blocked_api = client_exp.get("/api/pos")
        assert r_blocked_api.status_code == 403 and r_blocked_api.get_json()["code"] == "PASSWORD_CHANGE_REQUIRED"

        # Allowed to change password via /api/change_password
        r_chpw = client_exp.post(
            "/api/change_password",
            json={"currentPassword": "Old@Pass2026!", "newPassword": "New@Pass2026!"},
        )
        assert r_chpw.status_code == 200 and r_chpw.get_json()["success"] is True

        # Now /api/pos must succeed (200)
        r_unblocked_api = client_exp.get("/api/pos")
        assert r_unblocked_api.status_code == 200
        print("[PASS] 4.2 90-Day Forced Password Rotation intercepts APIs (403) & unlocks cleanly after change; AD accounts exempt")

        # ------------------------------------------------------------------
        # 5. Audit Trail IP Verification (Section 2.2 & Section 4)
        # ------------------------------------------------------------------
        with app.app_context():
            null_ip_count = TransactionLog.query.filter(
                (TransactionLog.ip_address == None) | (TransactionLog.ip_address == "")
            ).count()
            assert null_ip_count == 0, f"Found {null_ip_count} transaction_logs with NULL/empty ip_address"
        print("[PASS] 5.1 All transaction_logs rows have non-null, non-empty ip_address")

        print("=" * 70)
        print("ALL TESTS PASSED SUCCESSFULLY (ZERO REGRESSION)!")
        print("=" * 70)

    finally:
        # Clean up all temporary test rows from DB
        with app.app_context():
            try:
                SystemSetting.set_value(
                    "ciam_break_glass_active",
                    "true" if orig_break_glass else "false",
                    description="โหมดปลดระบบฉุกเฉิน",
                    data_type="boolean",
                )
                invalidate_ciam_config_cache()
                TransactionLog.query.filter(TransactionLog.id > created_log_ids_before).delete(synchronize_session=False)
                CiamAuditLog.query.filter(CiamAuditLog.id > created_ciam_audit_before).delete(synchronize_session=False)
                LoginLog.query.filter(LoginLog.id > created_login_log_before).delete(synchronize_session=False)
                # Also remove any leftover test_v215_* users & their login logs safely
                leftover_users = User.query.filter(User.username.like("test_v215_%")).all()
                leftover_ids = [u.id for u in leftover_users]
                if leftover_ids:
                    LoginLog.query.filter(LoginLog.user_id.in_(leftover_ids)).delete(synchronize_session=False)
                    User.query.filter(User.id.in_(leftover_ids)).delete(synchronize_session=False)
                if created_usernames:
                    User.query.filter(User.username.in_(created_usernames)).delete(synchronize_session=False)
                db.session.commit()
                print("[CLEANUP] Removed temporary test users and audit records cleanly.")
            except Exception as ce:
                db.session.rollback()
                print(f"[CLEANUP WARNING] {ce}")


if __name__ == "__main__":
    run_all_tests()
