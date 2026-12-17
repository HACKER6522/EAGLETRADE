"""Persistent signup intents and subscription state backed by the app PostgreSQL database."""
import secrets
from datetime import datetime, timezone
from backend.storage import get_db_connection


def init_subscription_tables():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS pending_signups (
                    signup_id VARCHAR(80) PRIMARY KEY,
                    username VARCHAR(50) NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    display_name VARCHAR(100),
                    client_id VARCHAR(50),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_subscriptions (
                    username VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
                    paypal_subscription_id VARCHAR(128) UNIQUE,
                    plan_id VARCHAR(128),
                    status VARCHAR(32) NOT NULL DEFAULT 'inactive',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("ALTER TABLE user_subscriptions ADD COLUMN IF NOT EXISTS admin_access_enabled BOOLEAN NOT NULL DEFAULT TRUE")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS site_access_attempts (
                    client_key CHAR(64) PRIMARY KEY,
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS demo_accounts (
                    username VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    created_by VARCHAR(100) NOT NULL DEFAULT 'admin'
                )
            """)
        conn.commit()
    finally:
        conn.close()


def create_pending_signup(username: str, password_hash: str, display_name: str = "", client_id: str = ""):
    clean = username.strip().lower()
    if not clean or len(clean) < 3:
        return {"s": "error", "message": "Username must be at least 3 characters."}
    signup_id = secrets.token_urlsafe(32)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_signups WHERE created_at < NOW() - INTERVAL '24 hours'")
            cur.execute("SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s)", (clean,))
            if cur.fetchone():
                return {"s": "error", "message": "Username already exists."}
            cur.execute("SELECT 1 FROM pending_signups WHERE LOWER(username) = LOWER(%s)", (clean,))
            if cur.fetchone():
                return {"s": "error", "message": "A signup is already pending for this username. Resume that signup or try again after 24 hours."}
            cur.execute(
                "INSERT INTO pending_signups (signup_id, username, password_hash, display_name, client_id) VALUES (%s, %s, %s, %s, %s)",
                (signup_id, clean, password_hash, (display_name or clean)[:100], (client_id or "")[:50]),
            )
        conn.commit()
        return {"s": "ok", "signup_id": signup_id, "message": "Signup saved. Complete PayPal subscription to activate your account."}
    except Exception as exc:
        conn.rollback()
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            return {"s": "error", "message": "That username is already registered or has a pending signup."}
        raise
    finally:
        conn.close()


def get_pending_signup(signup_id: str):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT signup_id, username, password_hash, display_name, client_id FROM pending_signups WHERE signup_id = %s", (signup_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def activate_pending_signup(signup_id: str, subscription_id: str, plan_id: str):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT signup_id, username, password_hash, display_name, client_id FROM pending_signups WHERE signup_id = %s FOR UPDATE", (signup_id,))
            row = cur.fetchone()
            if not row:
                return {"s": "error", "message": "Signup request not found or expired."}
            signup = dict(row)
            cur.execute("SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s)", (signup["username"],))
            if cur.fetchone():
                cur.execute("DELETE FROM pending_signups WHERE signup_id = %s", (signup_id,))
                conn.commit()
                return {"s": "error", "message": "Username is already registered."}
            cur.execute(
                "INSERT INTO users (username, password, display_name, client_id, token) VALUES (%s, %s, %s, %s, %s)",
                (signup["username"], signup["password_hash"], signup.get("display_name") or signup["username"], signup.get("client_id") or "XH01499", secrets.token_hex(32)),
            )
            cur.execute(
                "INSERT INTO user_subscriptions (username, paypal_subscription_id, plan_id, status, updated_at) VALUES (%s, %s, %s, 'active', %s)",
                (signup["username"], subscription_id, plan_id, datetime.now(timezone.utc)),
            )
            cur.execute("DELETE FROM pending_signups WHERE signup_id = %s", (signup_id,))
        conn.commit()
        return {"s": "ok", "message": "Subscription verified and account activated.", "username": signup["username"]}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_subscription_status(subscription_id: str, status: str) -> bool:
    normalized = (status or "").lower()
    if normalized not in {"active", "suspended", "cancelled", "expired", "inactive"}:
        return False
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE user_subscriptions SET status = %s, updated_at = %s WHERE paypal_subscription_id = %s",
                (normalized, datetime.now(timezone.utc), subscription_id),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    finally:
        conn.close()


def is_subscription_active(username: str) -> bool:
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status, admin_access_enabled FROM user_subscriptions WHERE LOWER(username) = LOWER(%s)", (username,))
            row = cur.fetchone()
            if not row or str(row["status"]).lower() != "active" or not row.get("admin_access_enabled", True):
                return False
            cur.execute("SELECT enabled FROM demo_accounts WHERE LOWER(username) = LOWER(%s)", (username,))
            demo = cur.fetchone()
            # Normal paid accounts have no demo_accounts row. Demo accounts must be enabled.
            return bool(demo["enabled"]) if demo else True
    finally:
        conn.close()


def is_demo_account(username: str) -> bool:
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM demo_accounts WHERE LOWER(username) = LOWER(%s)", (username,))
            return cur.fetchone() is not None
    finally:
        conn.close()


def create_demo_account(username: str, password_hash: str, display_name: str = "", created_by: str = "admin"):
    clean = (username or "").strip().lower()
    if len(clean) < 3 or len(clean) > 50:
        return {"s": "error", "message": "Username must be between 3 and 50 characters."}
    conn = get_db_connection()
    token = secrets.token_hex(32)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s)", (clean,))
            if cur.fetchone():
                return {"s": "error", "message": "Username already exists."}
            cur.execute("SELECT 1 FROM pending_signups WHERE LOWER(username) = LOWER(%s)", (clean,))
            if cur.fetchone():
                return {"s": "error", "message": "A signup is already pending for this username."}
            cur.execute(
                "INSERT INTO users (username, password, display_name, client_id, token) VALUES (%s, %s, %s, %s, %s)",
                (clean, password_hash, (display_name or clean)[:100], "DEMO", token),
            )
            cur.execute(
                "INSERT INTO user_subscriptions (username, paypal_subscription_id, plan_id, status, updated_at) VALUES (%s, NULL, 'demo', 'active', NOW())",
                (clean,),
            )
            cur.execute(
                "INSERT INTO demo_accounts (username, enabled, created_by) VALUES (%s, TRUE, %s)",
                (clean, (created_by or "admin")[:100]),
            )
        conn.commit()
        return {"s": "ok", "username": clean, "message": "Demo account created."}
    except Exception as exc:
        conn.rollback()
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            return {"s": "error", "message": "Username already exists."}
        raise
    finally:
        conn.close()


def list_demo_accounts():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT d.username, u.display_name, d.enabled, d.created_at, d.created_by
                FROM demo_accounts d JOIN users u ON u.username = d.username
                ORDER BY d.created_at DESC
            """)
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def set_demo_account_enabled(username: str, enabled: bool) -> bool:
    clean = (username or "").strip().lower()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE demo_accounts SET enabled = %s WHERE LOWER(username) = LOWER(%s)", (bool(enabled), clean))
            changed = cur.rowcount > 0
            if changed:
                cur.execute(
                    "UPDATE user_subscriptions SET status = %s, updated_at = NOW() WHERE LOWER(username) = LOWER(%s)",
                    ("active" if enabled else "inactive", clean),
                )
        conn.commit()
        return changed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_subscription(username: str):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT paypal_subscription_id, plan_id, status, updated_at FROM user_subscriptions WHERE LOWER(username) = LOWER(%s)", (username,))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def list_paid_subscribers():
    """List paid subscriber account metadata without exposing password hashes or auth tokens."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT u.username, u.display_name, u.client_id,
                       s.paypal_subscription_id, s.plan_id, s.status,
                       s.admin_access_enabled, s.updated_at
                FROM user_subscriptions s
                JOIN users u ON u.username = s.username
                LEFT JOIN demo_accounts d ON d.username = s.username
                WHERE s.paypal_subscription_id IS NOT NULL
                  AND d.username IS NULL
                ORDER BY s.updated_at DESC NULLS LAST, u.username ASC
            """)
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def set_paid_subscriber_access(username: str, enabled: bool) -> bool:
    """Admin access gate is separate from PayPal status so webhooks cannot undo it."""
    clean = (username or "").strip().lower()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE user_subscriptions
                SET admin_access_enabled = %s, updated_at = NOW()
                WHERE LOWER(username) = LOWER(%s)
                  AND paypal_subscription_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM demo_accounts d
                      WHERE LOWER(d.username) = LOWER(user_subscriptions.username)
                  )
            """, (bool(enabled), clean))
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



def get_site_access_lock(client_key: str):
    """Return active lock information for a hashed website-access client key."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT locked_until,
                       GREATEST(0, EXTRACT(EPOCH FROM (locked_until - NOW())))::INTEGER AS seconds_remaining
                FROM site_access_attempts
                WHERE client_key = %s AND locked_until > NOW()
            """, (client_key,))
            row = cur.fetchone()
            if not row:
                return {"locked": False, "seconds_remaining": 0}
            return {"locked": True, "seconds_remaining": int(row["seconds_remaining"] or 0)}
    finally:
        conn.close()


def record_site_access_failure(client_key: str, max_attempts: int = 3, lock_hours: int = 12):
    """Atomically count a failed password and lock the client after the limit."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO site_access_attempts (client_key, failed_attempts, locked_until, updated_at)
                VALUES (%s, 1, NULL, NOW())
                ON CONFLICT (client_key) DO UPDATE SET
                    failed_attempts = CASE
                        WHEN site_access_attempts.locked_until IS NOT NULL
                             AND site_access_attempts.locked_until <= NOW() THEN 1
                        ELSE site_access_attempts.failed_attempts + 1
                    END,
                    locked_until = CASE
                        WHEN site_access_attempts.locked_until IS NOT NULL
                             AND site_access_attempts.locked_until > NOW()
                            THEN site_access_attempts.locked_until
                        WHEN site_access_attempts.locked_until IS NOT NULL
                             AND site_access_attempts.locked_until <= NOW()
                            THEN NULL
                        WHEN site_access_attempts.failed_attempts + 1 >= %s
                            THEN NOW() + (%s * INTERVAL '1 hour')
                        ELSE NULL
                    END,
                    updated_at = NOW()
                RETURNING failed_attempts, locked_until,
                          CASE WHEN locked_until > NOW()
                               THEN GREATEST(0, EXTRACT(EPOCH FROM (locked_until - NOW())))::INTEGER
                               ELSE 0 END AS seconds_remaining
            """, (client_key, max_attempts, lock_hours))
            row = dict(cur.fetchone())
        conn.commit()
        return {
            "attempts": int(row["failed_attempts"]),
            "locked": bool(row["locked_until"] and row["seconds_remaining"] > 0),
            "seconds_remaining": int(row["seconds_remaining"] or 0),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def clear_site_access_failures(client_key: str):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM site_access_attempts WHERE client_key = %s", (client_key,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
