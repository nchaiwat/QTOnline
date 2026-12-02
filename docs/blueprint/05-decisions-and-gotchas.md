# 05. Architecture Decisions & Operational Gotchas (ADRs)

> **Application:** QT-Online (`qol`) | **CIAM Standard:** `v2.16.0`

---

## 1. Architecture Decision Records (ADRs)

### ADR-001: Zero-`.env` Runtime Configuration for CIAM, Telegram, SAP & AI
- **Decision:** All runtime integration parameters live in PostgreSQL (`system_settings` and `ciam_settings`) and are managed through `#page-settings`, with a 30s thread-safe cache invalidated on update.
- **Why:** Allows rotating CIAM secrets, toggling Break-Glass emergency login, or tuning `ciam_idle_timeout_minutes` without SSH, `.env` edits, or container rebuilds.

### ADR-002: Clock-Skew-Proof HMAC Login Challenge (v2.16.0)
- **Decision:** Layer 3 Bot Timing Guard uses a server-signed HMAC-SHA256 challenge (`GET /api/v1/auth/login-challenge` with `Cache-Control: no-store`) and evaluates `server_now_ms - signed_server_ts_ms` (`350ms` to `24h`), with a client monotonic `performance.now()` fallback (`client_elapsed_ms`).
- **Why:** Eliminates false-positive `400` rejections when user PC clocks run ahead of the server or when Password Manager autofill submits quickly, and automatically refreshes expired challenges via `X-Challenge-Expired: 1`.

### ADR-003: Strict "No SAP Simulation" & 20% SAP-Only Product Discount
- **Decision:** Never fabricate simulated SAP SO numbers when SAP B1 Service Layer is disabled or unreachable. `Product.discountPercent` (default `20.0%`) is forwarded to SAP B1 `DocumentLines.DiscountPercent` **only**, without altering QT-Online quotation pricing.
- **Why:** Prevents accounting/ERP mismatches and preserves internal quotation margin logic.

### ADR-004: Zero-Impact In-App System Blueprint (Lazy-Loaded Mermaid)
- **Decision:** Serve `docs/blueprint/*.md` from a fixed allowlist (`BLUEPRINT_FILES`) restricted to `Administrator`/`Auditor` roles, and dynamically lazy-load `mermaid.js` in `app.html` only when an Admin opens the Blueprint tab.
- **Why:** Prevents path traversal, blocks non-admin access (`403`), and adds zero JS/CSS load overhead for `Sale` and `Sale Admin` users.

### ADR-005: Single-File SPA Batch DOM Rendering & Server-Side SQL Aggregation
- **Decision:** All dynamic tables in `app.html` build arrays (`htmlParts.push(...)`) and assign `innerHTML = htmlParts.join('')` once; `/api/dashboard/stats` executes SQL `COUNT`/`SUM`/`GROUP BY` directly in PostgreSQL.
- **Why:** Eliminates $O(N^2)$ DOM reflow stalls and prevents memory/CPU bottlenecks as quotation volume grows.

---

## 2. Critical Operational Gotchas

1. **Windows Local Dev (`Python 3.14` Socket Bug):** Run with `.\venv\Scripts\python.exe app.py` and keep `debug=False` in `app.run(...)` to avoid Werkzeug reloader `[WinError 10014]` socket crashes.
2. **Traefik Port Conflict on VPS:** Never expose host `ports: - "80:80"` in `docker-compose.yml`; Traefik already binds host ports `80` and `443` and routes via `root_default`.
3. **Production Deployment Rebuild:** Always run `cd /var/www/QT-Online` then `docker compose up -d --no-deps --build web` so `app.html`, `docs/blueprint/`, and Python changes are baked into the container image.
4. **Honeypot & Password Manager Compatibility:** Real `#username` and `#password` inputs must declare `autocomplete="username"` and `autocomplete="current-password"`, while off-screen honeypot fields (`corporate_fax`, `security_honey`) declare `autocomplete="off"` and `tabindex="-1"`.
5. **Existing Production Accounts on 90-Day Policy:** Local accounts created before v2.15.0 default `must_change_password=False`; AD/SSO users (`use_ad_auth=True`) are always exempt from local password rotation.
6. **Async External Calls:** Keep Telegram notifications inside `threading.Thread(target=..., daemon=True).start()` with config pre-resolved before thread start so Flask request latency stays low.

---

## 3. Pre-Commit Checklist (Docs-as-Code)

- [ ] Tested locally using `.\venv\Scripts\python.exe` (syntax + functional + regression tests).
- [ ] Updated affected files in `docs/blueprint/*.md` if any API route, DB model, service, or business flow changed.
- [ ] Verified **Zero Secrets** in `docs/blueprint/*.md` (no real passwords, tokens, API keys, or DB connection strings).
- [ ] Updated `HANDOFF.md` with clear summary of changes before `git push origin main`.
