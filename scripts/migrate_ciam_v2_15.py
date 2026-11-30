import os
import sys
import json

# Ensure project root is in sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import app
from extensions import db
from models import SystemSetting, TransactionLog, User, CiamSetting
from utils_ciam import init_default_ciam_settings
from sqlalchemy import text


def run_migration():
    print("=" * 60)
    print("Starting CIAM Spec v2.15.0 Enterprise Database Migration...")
    print("=" * 60)

    with app.app_context():
        # 1. Ensure all tables exist
        print("1. Verifying base tables...")
        db.create_all()
        print("   -> Base tables verified.")

        # 2. Add v2.11 / v2.12 / v2.15 columns to users table (additive & safe for existing users)
        print("2. Checking/adding columns on 'users' table...")
        user_alters = [
            ("use_ad_auth", "ALTER TABLE users ADD COLUMN IF NOT EXISTS use_ad_auth BOOLEAN DEFAULT TRUE;"),
            ("password_changed_at", "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_changed_at TIMESTAMP WITHOUT TIME ZONE DEFAULT CURRENT_TIMESTAMP;"),
            ("must_change_password", "ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN DEFAULT FALSE;"),
            ("status_updated_at", "ALTER TABLE users ADD COLUMN IF NOT EXISTS status_updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT CURRENT_TIMESTAMP;"),
        ]
        for col_name, sql in user_alters:
            try:
                db.session.execute(text(sql))
                db.session.commit()
                print(f"   -> users.{col_name}: OK")
            except Exception as e:
                print(f"   -> users.{col_name} notice: {e}")
                db.session.rollback()

        # Backfill NULLs safely without forcing existing accounts to change password immediately
        try:
            db.session.execute(
                text(
                    'UPDATE users SET '
                    'password_changed_at = COALESCE(password_changed_at, "createdAt", CURRENT_TIMESTAMP), '
                    'status_updated_at = COALESCE(status_updated_at, "createdAt", CURRENT_TIMESTAMP), '
                    'must_change_password = COALESCE(must_change_password, FALSE);'
                )
            )
            db.session.execute(text("ALTER TABLE users ALTER COLUMN must_change_password SET DEFAULT FALSE;"))
            db.session.execute(text("ALTER TABLE users ALTER COLUMN must_change_password SET NOT NULL;"))
            db.session.commit()
            print("   -> Backfilled existing users safely (must_change_password=FALSE).")
        except Exception as e:
            print(f"   -> Backfill users notice: {e}")
            db.session.rollback()

        # 3. Add ip_address NOT NULL + index on transaction_logs
        print("3. Checking/adding 'ip_address' on 'transaction_logs'...")
        try:
            col_check = db.session.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='transaction_logs' AND column_name='ip_address';"
                )
            ).fetchone()
            if not col_check:
                db.session.execute(text("ALTER TABLE transaction_logs ADD COLUMN ip_address VARCHAR(50);"))
                db.session.commit()

            # Backfill existing rows from JSON details if present, else '127.0.0.1 (SYSTEM)'
            rows = db.session.execute(
                text("SELECT id, details FROM transaction_logs WHERE ip_address IS NULL OR TRIM(ip_address) = '';")
            ).fetchall()
            for row_id, det in rows:
                resolved_ip = "127.0.0.1 (SYSTEM)"
                if det:
                    try:
                        obj = json.loads(det) if isinstance(det, str) else det
                        if isinstance(obj, dict):
                            raw_ip = obj.get("ip") or obj.get("client_ip") or obj.get("clientIp")
                            if raw_ip and str(raw_ip).strip():
                                resolved_ip = str(raw_ip).split(",")[0].strip()[:50]
                    except Exception:
                        pass
                db.session.execute(
                    text("UPDATE transaction_logs SET ip_address = :ip WHERE id = :id"),
                    {"ip": resolved_ip, "id": row_id},
                )
            db.session.commit()

            db.session.execute(text("ALTER TABLE transaction_logs ALTER COLUMN ip_address SET DEFAULT '127.0.0.1 (SYSTEM)';"))
            db.session.execute(text("ALTER TABLE transaction_logs ALTER COLUMN ip_address SET NOT NULL;"))
            db.session.execute(text("CREATE INDEX IF NOT EXISTS idx_trans_logs_ip ON transaction_logs(ip_address);"))
            db.session.commit()
            print("   -> transaction_logs.ip_address (NOT NULL) & idx_trans_logs_ip: OK")
        except Exception as e:
            print(f"   -> transaction_logs.ip_address notice: {e}")
            db.session.rollback()

        # 4. Initialize default CIAM v2.15.0 runtime settings (idle timeout, warning seconds, TTL)
        print("4. Initializing default Central IAM v2.15.0 runtime parameters...")
        init_default_ciam_settings()
        print("   -> Central IAM runtime settings initialized.")

        # 5. Record migration audit entry
        TransactionLog.log(
            category="system_setting",
            action="migration_v2_15",
            status="success",
            ip_address="127.0.0.1 (SYSTEM)",
            message="Database migration for CIAM Enterprise Specification v2.15.0 completed successfully.",
            triggered_by="system:migration_script",
        )
        print("5. Recorded migration event in transaction_logs.")

    print("=" * 60)
    print("CIAM v2.15.0 Migration completed successfully!")
    print("=" * 60)


if __name__ == "__main__":
    run_migration()
