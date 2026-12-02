# 04. Data Model (ER Diagram), API & RBAC Matrix

> **Application:** QT-Online (`qol`) | **Database:** PostgreSQL 15

---

## 1. Entity Relationship Diagram

```mermaid
erDiagram
    users ||--o{ purchase_orders : "owns (sale_user_id)"
    users ||--o{ comments : "writes"
    users ||--o{ notifications : "receives"
    users ||--o{ promotions : "creates"
    users ||--o{ login_logs : "authenticates"
    promotions ||--o{ purchase_orders : "applied_to (promotion_id)"
    purchase_orders ||--|{ po_items : "contains (order_by id)"
    purchase_orders ||--o{ comments : "has"
    customers ||--o{ purchase_orders : "billed_to (customerId)"
    products ||--o{ po_items : "referenced_by (productId)"

    users {
        int id PK
        string username UK
        string role
        string status
        boolean use_ad_auth
        boolean must_change_password
        datetime password_changed_at
        datetime status_updated_at
        string sap_account
        boolean can_use_sap_api
    }
    purchase_orders {
        int id PK
        string poNumber UK
        string customerId FK
        int sale_user_id FK
        float amount
        string status
        string accessToken UK
        int promotion_id FK
        float promotion_discount
        string sap_doc_num
        string customer_ref_no
    }
    po_items {
        int id PK
        int po_id FK
        int productId FK
        string productCode
        int qty
        float price
        float discount
        float total
        boolean is_gift
    }
    promotions {
        int id PK
        string code UK
        string promo_type
        float min_order_amount
        float discount_value
        boolean is_active
    }
    system_settings {
        int id PK
        string key UK
        text value
        string category
        string data_type
    }
    transaction_logs {
        int id PK
        string category
        string action
        string status
        string ip_address
        string message
        string triggered_by
        datetime created_at
    }
```

### Key Auxiliary Tables
- **`ciam_settings`:** M2M key, allowed IPs whitelist, `is_enabled`, `default_role`.
- **`ciam_audit_logs`:** M2M directory API request audit trail (`list_accounts`, `update_account_status`, `create_account`).
- **`login_logs`:** Direct/SSO login attempts (`SUCCESS`, `FAILED_CREDENTIALS`, `ACCOUNT_DISABLED`, `USER_NOT_FOUND`).

---

## 2. Core API Matrix

| Channel | Method & Endpoint | Auth / Guard | Audit Log Action |
| :--- | :--- | :--- | :--- |
| **Bot Defense** | `GET /api/v1/auth/login-challenge` | Public (`no-store`) | `BOT_TIMING_VIOLATION` on invalid submit |
| **Auth** | `POST /login`, `GET /logout`, `POST /api/auth/keep-alive` | Public / Session | `direct_login_success`, `login_failed`, `logout` |
| **Password Policy** | `POST /api/change_password`, `POST /api/auth/local/change-password` | `@login_required` | `local_password_changed` |
| **SSO (Group B)** | `GET /api/auth/sso/config`, `POST /api/auth/sso/authorize-url`, `POST /api/auth/sso/callback`, `GET /auth/start`, `GET /auth/callback`, `POST /api/auth/sso/break-glass-toggle` | Public / Admin (`break-glass-toggle`) | `login_success`, `sso_login_failed`, `toggle_break_glass` |
| **Directory (Group C)** | `GET /api/v1/directory/accounts`, `POST /api/v1/directory/accounts`, `PATCH /api/v1/directory/accounts/<username>/status` (+ `/api/directory/...` aliases) | `X-Management-API-Key` + IP Whitelist | `CiamAuditLog` + `TransactionLog` |
| **Settings (Group A)** | `GET/PUT /api/settings/ciam-sso`, `POST .../test-connection`, `POST /api/settings/ciam-agent/sync-now` | `Administrator` | `update_ciam_settings`, `immediate_sync` |
| **Blueprint (Group I)** | `GET /api/v1/system/blueprint`, `GET /api/v1/system/blueprint/export` (+ `/api/system/...` aliases) | `Administrator` / `Auditor` | `VIEW_SYSTEM_BLUEPRINT`, `EXPORT_SYSTEM_BLUEPRINT` |
| **AI Copilot (Group E)** | `GET /api/ai/status`, `GET/PUT /api/settings/ai`, `POST /api/settings/ai/test`, `POST /api/ai/chat` | Authenticated / `Administrator` (Settings) | `ai_settings_updated` |
| **Core Business** | `/api/dashboard/stats`, `/api/pos*`, `/api/customers*`, `/api/products*`, `/api/promotions*`, `/api/purchase-orders/<id>/create-sap-so` | `@login_required` + Role Checks | Comments & `TransactionLog` |
| **Customer Portal** | `GET /p/<token>`, `GET /p/<token>/pdf`, `GET /api/p/<token>`, `POST /api/p/<token>/sign` | UUID `accessToken` | `Comment` + Telegram Alert |

---

## 3. RBAC Permission Matrix

| Capability | `Administrator` | `Sale Admin` | `Sale` | Customer (`accessToken`) | CIAM M2M (`API Key`) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Create / View Own Quotations | ✅ | ✅ | ✅ | View single QT only | ❌ |
| Approve / Reject / Cancel Quotations | ✅ | ✅ | ❌ | Sign Approved QT only | ❌ |
| Manage Customers & Products | ✅ | ✅ | View / Select | ❌ | ❌ |
| Manage Promotions & Master Settings | ✅ (Full) | ✅ (Promotions) | View / Apply | ❌ | ❌ |
| Create SAP B1 Sales Order | ✅ (if `can_use_sap_api`) | ✅ (if `can_use_sap_api`) | ✅ (if `can_use_sap_api`) | ❌ | ❌ |
| User Management | ✅ | ❌ | ❌ | ❌ | Directory Sync Only |
| System Settings (CIAM / Telegram / SAP / AI / Logs) | ✅ | ❌ | ❌ | ❌ | ❌ |
| **System Blueprint Viewer & Export** | ✅ | ❌ (`403`) | ❌ (`403`) | ❌ (`401/403`) | ❌ |
| In-App AI Copilot Chat (Read-Only) | ✅ (when enabled) | ✅ (when enabled) | ✅ (when enabled) | ❌ | ❌ |
