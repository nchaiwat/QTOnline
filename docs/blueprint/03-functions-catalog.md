# 03. Functions & Services Catalog (QT-Online)

> **Application:** QT-Online (`qol`) | **CIAM Standard:** `v2.16.0`

---

## 1. Authentication, Bot Defense & Session Guards (`app.py`, `utils_ciam.py`)

| Symbol / Route | Purpose | Input / Output | Business Rules & Guardrails | File Reference |
| :--- | :--- | :--- | :--- | :--- |
| `ciam_enterprise_session_guard()` | Global `@app.before_request` guard | Inspects Flask `session` & `current_user` → passes or returns `401`/`403` | Enforces Idle Timeout, Hard TTL, and Forced Password Rotation; exempts public, `/p/`, `/auth/`, `/api/v1/auth/login-challenge`, `/api/v1/directory/` | `app.py` |
| `get_login_challenge()` | Issues clock-skew-proof timing token | `GET /api/v1/auth/login-challenge` → `{challenge_token, server_ts_ms, min_elapsed_ms}` | Sets `Cache-Control: no-store`; signed with `app.config["SECRET_KEY"]` | `app.py`, `utils_ciam.py` |
| `create_login_challenge()` / `verify_login_challenge()` | HMAC-SHA256 challenge sign & verify | Token `ts.nonce.sig` → `(ok, delta_ms, reason)` | Pure server-clock delta: `< 350ms` (`TOO_FAST`), `> 24h` (`EXPIRED_CHALLENGE`), bad HMAC (`INVALID_SIGNATURE`) | `utils_ciam.py` |
| `SpokeRateLimiter` | Sliding-window IP rate limiter | `is_allowed(ip)` → `(bool, retry_after)` | 10 req / 60s; skips Corporate Whitelist (`127.0.0.1`, `172.18.0.1`, `157.173.219.153`, `49.231.185.245`, `58.8.190.63`) | `utils_ciam.py` |
| `login()` | Direct login + 3-Layer Bot Defense | `POST /login` `{username, password, honeypots, login_challenge}` → JSON | Supports Windows AD (`LogonUserW`), Linux AD Gateway, Local `bcrypt`; logs `LoginLog` & `TransactionLog` | `app.py` |
| `logout()` | Session & cookie teardown | `GET /logout` → redirect `/login` or CIAM `/portal` | Clears `remember_token` and Flask session; routes SSO users back to CIAM Portal | `app.py` |
| `auth_keep_alive()` | Extends active idle timer | `POST /api/auth/keep-alive` → JSON | Updates `session["last_activity_at"]` only on explicit user action | `app.py` |
| `change_password()` | Self-service / forced password update | `POST /api/change_password` & `/api/auth/local/change-password` | Validates Spec G complexity (8–16 chars, upper, lower, digit, special, no username); resets `must_change_password` | `app.py`, `utils_ciam.py` |

---

## 2. CIAM Directory, SSO & System Blueprint (`app.py`, `utils_ciam.py`)

| Symbol / Route | Purpose | Input / Output | Business Rules & Guardrails | File Reference |
| :--- | :--- | :--- | :--- | :--- |
| `get_ciam_config()` / `init_default_ciam_settings()` | Dynamic Zero-`.env` CIAM settings | Reads/seeds `system_settings` (`category="central_iam"`) | 30s thread-safe in-memory cache invalidated immediately on `PUT` | `utils_ciam.py` |
| `verify_rs256_jwt()` / `exchange_oauth_code()` | OIDC PKCE token exchange & RS256 JWKS check | Auth `code` + `code_verifier` → decoded ID token claims | Fail-closed on `InvalidSignature`, checks `exp`, `iss`, `aud` | `utils_ciam.py` |
| `execute_ciam_command()` / `sync_with_ciam_now()` | Mode C reconciliation & command executor | Pushes local directory snapshot; executes `PROVISION_USER`, `DISABLE_USER`, `ENABLE_USER` | Protected Admin Guard; No Blind Re-activation (D.6); Least Privilege default role `Sale` | `utils_ciam.py` |
| `get_system_blueprint_api()` | Returns structured Blueprint sections | `GET /api/v1/system/blueprint` → `{sections, last_updated_at}` | Admin/Auditor RBAC (`403` otherwise); logs `VIEW_SYSTEM_BLUEPRINT` with Client IP | `app.py` |
| `export_system_blueprint_api()` | Downloads combined Markdown Blueprint | `GET /api/v1/system/blueprint/export` → `.md` attachment | Admin/Auditor RBAC; logs `EXPORT_SYSTEM_BLUEPRINT` with Client IP | `app.py` |

---

## 3. Quotations, Promotions, SAP B1 & Utilities (`app.py`, `utils.py`, `api_document_upload.py`)

| Symbol / Route | Purpose | Input / Output | Business Rules & Guardrails | File Reference |
| :--- | :--- | :--- | :--- | :--- |
| `get_dashboard_stats()` | Server-side SQL aggregation dashboard | `GET /api/dashboard/stats` → KPI totals, monthly chart, status counts | Uses `func.count`, `func.sum`, `GROUP BY` directly in PostgreSQL (no full table scan) | `app.py` |
| `manage_pos()` / `manage_po()` | Quotation CRUD & approval lifecycle | `/api/pos`, `/api/pos/<id>` | Computes multi-step discounts & promotions server-side; triggers async Telegram notification | `app.py` |
| `evaluate_promotions()` | Real-time promotion evaluation | `POST /api/promotions/evaluate` → best or eligible promotions + `free_gifts` | Supports `ORDER_DISCOUNT_FIXED`, `ORDER_DISCOUNT_PERCENT`, multi-item `BUY_X_GET_Y` | `app.py` |
| `sign_customer_po()` / `_generate_pdf_bytes()` | Customer digital signature & PDF print | `POST /api/p/<token>/sign` → signed PDF | Blocks signing when `status == 'Draft'` (`400`); embeds signature image via WeasyPrint/`pypdf` | `app.py` |
| `_sync_to_sap_b1()` / `create_sap_so()` | Create Sales Order in SAP B1 Service Layer | `POST /api/purchase-orders/<id>/create-sap-so` | Sends `CostingCode: SALE-DL`, product `DiscountPercent`, `NumAtCard`, `Comments` (`[:1000]`); strictly no simulation | `app.py` |
| `upload_customer_location()` / `upload_customer_po_file()` | Upload customer map & PO PDF/images | `POST /api/pos/<id>/upload-*` | Max 10MB; compresses images/PDFs; validates owner or Admin/Sale Admin | `api_document_upload.py` |
| `now_bangkok()` / `ensure_bangkok()` | Unified Bangkok (`Asia/Bangkok`) timestamps | `datetime` → timezone-aware Bangkok `datetime` | Treats naive DB timestamps as UTC and converts to UTC+7 | `utils.py` |
| `send_telegram_msg()` | Asynchronous Telegram notification sender | Message text → background daemon thread | Pre-resolves token & chat ID from `SystemSetting` before spawning thread | `utils.py` |
| `encrypt_string()` / `decrypt_string()` | Fernet symmetric secret encryption | Plaintext ↔ ciphertext | Uses `ENCRYPTION_KEY` environment key for SAP & AI credentials | `utils.py` |
