# 01. System Architecture & Infrastructure (QT-Online / QOL)

> **Application:** QT-Online (`qol` — Window Asia Quotation On-Line)  
> **App Version:** `1.7.4` | **CIAM Spoke Standard:** `v2.16.0`  
> **Classification:** Internal Enterprise Architecture Blueprint (Zero-Secrets Compliant)

---

## 1. Tech Stack Overview

| Layer | Technology / Library | Purpose | Source Reference |
| :--- | :--- | :--- | :--- |
| **Web Backend** | Python 3.11+ / Flask 3.0+ / Gunicorn | Core REST API, SSR shell delivery, Session & RBAC guards | `app.py`, `extensions.py` |
| **ORM & Auth** | Flask-SQLAlchemy, Flask-Login, Flask-Bcrypt, Flask-Limiter | Data persistence, cookie sessions, password hashing, rate limiting | `models.py`, `extensions.py` |
| **Database** | PostgreSQL 15 (`psycopg2` / `psycopg`) | Relational store with composite performance indexes | `models.py`, `docker-compose.yml` |
| **PDF & QR** | WeasyPrint, `pypdf`, `qrcode[pil]`, Pillow | Standard quotation PDF generation & Customer Portal QR codes | `app.py`, `po_print.html` |
| **Security & Crypto** | `cryptography` (Fernet, RS256 JWKS), HMAC-SHA256 | Encrypting SAP/AI/CIAM secrets, JWT verification, HMAC login challenges | `utils.py`, `utils_ciam.py` |
| **Frontend SPA** | Vanilla JS + Tailwind CSS + Lucide Icons + Chart.js + SignaturePad + Marked + Mermaid (Lazy) | Multi-tab SPA, Dashboard charts, Digital signature, In-App Blueprint | `app.html`, `login.html`, `customer_portal.html` |
| **Reverse Proxy** | Nginx Alpine (Gzip + Keepalive 32) behind Traefik TLS | Static/API proxying, gzip compression, HTTPS termination | `nginx.conf`, `docker-compose.yml` |

---

## 2. Deployment Topologies & Ports

| Environment | Entry Point | Web / App Port | Database | Network / Proxy |
| :--- | :--- | :--- | :--- | :--- |
| **Production VPS (`srv832658`)** | `https://qol.windowasia.com` | Traefik (`443` TLS) → `qt-online-nginx` (`80` internal) → `qt-online-web` (`8000` Gunicorn) | `qt-online-db` (`5432`, DB `qt_online_db`) | External Docker network `root_default` + internal `qt-network` |
| **Local Development (Windows)** | `http://127.0.0.1:8080/` | Flask Dev Server (`127.0.0.1:8080`, `debug=False`) | Local PostgreSQL (`127.0.0.1:5432`, DB `po_online_db`) | Direct localhost (Python `.\venv\Scripts\python.exe`) |

> **Port Isolation Rule:** `docker-compose.yml` must **never** bind host `ports: - "80:80"` on VPS because Traefik owns host ports `80` and `443`.

---

## 3. System Architecture Topology

```mermaid
flowchart TD
    UserBrowser["Employee / Admin Browser"] -->|HTTPS 443| Traefik["Traefik Reverse Proxy"]
    CustomerPhone["Customer Mobile / Browser (/p/token)"] -->|HTTPS 443| Traefik
    CiamServer["Window Asia Central IAM (ciam.windowasia.com)"] -->|M2M HTTPS + X-Management-API-Key| Traefik

    Traefik -->|root_default:80| Nginx["qt-online-nginx (Gzip + Keepalive)"]
    Nginx -->|qt-network:8000| FlaskApp["qt-online-web (Gunicorn + Flask App)"]

    FlaskApp -->|SQLAlchemy Pool| PostgresDB["qt-online-db (PostgreSQL 15)"]
    FlaskApp -->|Local Disk Volumes| Storage["/app/uploads & /app/instance"]
    FlaskApp -->|Docs-as-Code| BlueprintDocs["docs/blueprint/*.md"]

    FlaskApp -->|OIDC PKCE + JWKS + Agent Heartbeat| CiamServer
    FlaskApp -->|Windows LogonUserW / AD Gateway| AdService["Active Directory / AD Gateway"]
    FlaskApp -->|Service Layer v2 HTTPS| SapB1["SAP Business One Service Layer"]
    FlaskApp -->|Async Daemon Thread| TelegramAPI["Telegram Bot API"]
    FlaskApp -->|Zero-Training Headers HTTPS| AiProvider["AI Provider (Google / OpenAI / Anthropic / Ollama)"]
```

---

## 4. External Dependencies & Runtime Config Keys (Zero-Secrets)

All sensitive credentials are encrypted or stored dynamically in `system_settings` / `ciam_settings` or injected via container environment variables — **never** hardcoded in documentation or source code.

| Dependency | Config Storage (`system_settings` / Env Var Names) | Notes |
| :--- | :--- | :--- |
| **PostgreSQL** | Env: `DB_HOST`, `DB_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `DATABASE_URL` | `pool_size=10`, `pool_recycle=1800`, `pool_pre_ping=True` |
| **Flask & Crypto** | Env: `SECRET_KEY`, `ENCRYPTION_KEY` | Used for session cookies, HMAC login challenge, Fernet encryption |
| **Central IAM (CIAM)** | `ciam_base_url`, `ciam_client_id`, `ciam_client_secret`, `ciam_sso_enabled`, `ciam_break_glass_active`, `ciam_ad_gateway_url`, `ciam_auto_provision_group`, `ciam_session_ttl_minutes`, `ciam_idle_timeout_minutes`, `ciam_idle_warning_seconds` | Mode A Two-Way + Mode C Immediate Sync (`X-CIAM-Framework-Version: 2.16.0`) |
| **SAP Business One** | `sap_b1_enabled`, `sap_b1_base_url`, `sap_b1_company_db`, `sap_b1_default_bu` + per-user `users.sap_account`, `users.sap_password` (encrypted) | Automated per-user logon verification; strict No Simulation rule |
| **Telegram Bot** | `telegram_enabled`, `telegram_bot_token`, `telegram_group_id`, `telegram_api_base_url` | Executed via non-blocking `threading.Thread(..., daemon=True)` |
| **AI Copilot** | `ai_copilot_enabled`, `ai_provider`, `ai_model`, `ai_api_key` (encrypted), `ai_base_url`, `ai_system_prompt`, `ai_allow_mcp_tools` | Strict Read-Only + DLP masking + Zero-Training headers |
