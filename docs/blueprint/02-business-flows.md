# 02. Core Business Flows & Sequences (QT-Online)

> **Application:** QT-Online (`qol`) | **CIAM Standard:** `v2.16.0`

---

## 1. Authentication, 3-Layer Bot Defense & Session Lifecycle

QT-Online protects `/login` with a 3-layer in-app defense (Sliding-Window IP Rate Limit, Decoy Honeypot Trap, and Clock-Skew-Proof Server-Signed HMAC Challenge) and supports both OIDC PKCE S256 SSO and Break-Glass / Local fallback.

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser (login.html)
    participant S as QT-Online Backend (app.py)
    participant C as Central IAM (OIDC/JWKS)
    participant DB as PostgreSQL

    Note over B,S: Direct Login with 3-Layer Bot Defense (v2.16.0)
    B->>S: GET /api/v1/auth/login-challenge
    S-->>B: 200 {challenge_token: ts.nonce.hmac, min_elapsed_ms: 350} (no-store)
    B->>S: POST /login {username, password, corporate_fax, security_honey, login_challenge}
    S->>S: Layer 1: SpokeRateLimiter (10 req/60s + Corporate Whitelist)
    S->>S: Layer 2: Honeypot check (Silent 401 if filled)
    S->>S: Layer 3: verify_login_challenge (Server-Clock delta >= 350ms, <= 24h)
    alt Challenge expired or bad signature
        S-->>B: 400 + Header X-Challenge-Expired: 1
        B->>S: Auto-refresh GET /api/v1/auth/login-challenge
    else Valid timing
        S->>DB: Lookup User (AD Gateway if use_ad_auth else Local bcrypt)
        S->>DB: Write LoginLog & TransactionLog (with real Client IP)
        S-->>B: 200 {success: true, must_change_password}
    end

    Note over B,C: OIDC PKCE S256 SSO Flow
    B->>S: POST /api/auth/sso/authorize-url
    S-->>B: {authorize_url, code_verifier, state}
    B->>C: Redirect to CIAM Authorize (PKCE S256)
    C-->>B: Redirect back /auth/callback?code=...&state=...
    B->>S: GET /auth/callback
    S->>C: Exchange Code + verify_rs256_jwt via JWKS
    S->>DB: Resolve User (JIT or match) & check status == active
    S-->>B: Set HttpOnly Session & Redirect /
```

### Dual-Timer Session & 90-Day Local Password Rotation
- **Dual-Timer Guard (`@app.before_request`):** Checks `last_activity_at` against `ciam_idle_timeout_minutes` and `login_at` against `ciam_session_ttl_minutes`. Exempts `/p/`, `/api/p/`, `/api/v1/directory/`, `/auth/`, `/api/auth/sso/`, `/api/v1/auth/login-challenge`, and `/health`. Passive `/api/notifications` polls do not reset the idle timer; explicit user activity / `POST /api/auth/keep-alive` does.
- **90-Day Password Rotation:** Enforced strictly on Local accounts (`use_ad_auth = False`) via `is_local_password_expired()` and `users.must_change_password`. AD/SSO accounts (`use_ad_auth = True`) are exempt.

---

## 2. Quotation Lifecycle & Customer Portal Digital Signature

```mermaid
sequenceDiagram
    autonumber
    participant Sale as Sale / Sale Admin
    participant App as QT-Online API
    participant TG as Telegram Thread
    participant Cust as Customer (/p/token)

    Sale->>App: POST /api/pos (Items + Discounts + Promotion)
    App->>App: Server recalculates subtotal, multi-step discount & promo
    App-->>Sale: 201 Created (Status: Draft / Pending Approval)
    App-)TG: Daemon Thread notifies approval group
    Note over Sale,App: Sale Admin / Admin approves QT
    Cust->>App: GET /p/<accessToken>
    alt QT Status == Draft
        App-->>Cust: Preview-Only mode (Signature pad hidden)
    else QT Status == Approved
        App-->>Cust: Full Quotation + Signature Pad
        Cust->>App: POST /api/p/<accessToken>/sign (Signature PNG)
        App->>App: Generate signed PDF (WeasyPrint) & update status
        App-)TG: Daemon Thread notifies customer signature
    end
```

---

## 3. Promotion Evaluation & Multi-Gift Ordering

- Controlled centrally by `SystemSetting`: `promotion_system_enabled` (Master ON/OFF) and `promotion_selection_mode` (`auto` or `manual`), enforcing **1 promotion per quotation** (Mutually Exclusive).
- Supports 3 promotion types: `ORDER_DISCOUNT_FIXED`, `ORDER_DISCOUNT_PERCENT` (with `max_discount_amount` cap), and `BUY_X_GET_Y`.
- For `BUY_X_GET_Y` without fixed `reward_product_code`, `/api/promotions/evaluate` evaluates **all qualifying line items** and returns `free_gifts` with `targetTempId` / `targetProductCode` so `app.html` inserts each 0.00 THB gift row immediately after its parent item, persisted in order via `PurchaseOrder.items` (`order_by="POItem.id"`).

---

## 4. SAP Business One Sales Order Creation (No Simulation Rule)

```mermaid
sequenceDiagram
    autonumber
    participant U as Authorized User
    participant App as QT-Online Backend
    participant SAP as SAP B1 Service Layer

    U->>App: GET /api/me/sap-status (on app init / profile save)
    App->>SAP: POST /b1s/v2/Login (User's encrypted sap_account & sap_password)
    SAP-->>App: Session Cookie / Error
    App-->>U: Enable or Disable "Create SO" button (Real Status Only)

    U->>App: POST /api/purchase-orders/<id>/create-sap-so {customer_ref_no, sap_remarks}
    App->>SAP: Login & POST /b1s/v2/Orders (CostingCode: SALE-DL, Line DiscountPercent, NumAtCard, Comments <= 1000)
    SAP-->>App: DocNum & DocEntry
    App-->>U: Update PO sap_doc_num / sap_sync_status & return result
```

---

## 5. CIAM Directory Sync & Error Handling (Mode A & Mode C)

- **Mode A Inbound:** Central IAM calls `GET /api/v1/directory/accounts`, `POST /api/v1/directory/accounts` (supports Local password provisioning + AD matching), and `PATCH /api/v1/directory/accounts/<username>/status` with `X-Management-API-Key` + IP Whitelist (`CiamSetting`). Protected Admin accounts cannot be disabled.
- **Mode C Immediate Sync:** Admin clicks `[ซิงก์บัญชีผู้ใช้กับ CIAM ทันที]` → `POST /api/settings/ciam-agent/sync-now` → `sync_with_ciam_now()` sends full local directory snapshot (`framework_version: 2.16.0`) and executes returned `pending_commands` (`PROVISION_USER`, `DISABLE_USER`, `ENABLE_USER`) respecting No Blind Re-activation (Spec D.6).
- **Error Handling:** All auth/security/CIAM failures record structured Thai/English messages and real Client IP into `transaction_logs` (`TransactionLog.log()`).
