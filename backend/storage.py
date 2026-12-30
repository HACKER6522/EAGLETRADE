import os
import hashlib
import secrets
import json
from typing import Optional
import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv
from backend.security import verify_password, is_password_hash, hash_password

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

def get_db_connection():
    if not DATABASE_URL:
        raise ValueError("DATABASE_URL environment variable is not set in your .env file!")
    # Neon PostgreSQL requires sslmode=require (typically included in the connection string)
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    return conn

def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # Create PostgreSQL tables with proper SERIAL auto-increment syntax
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            username VARCHAR(50) PRIMARY KEY,
            password TEXT NOT NULL,
            display_name VARCHAR(100),
            client_id VARCHAR(50),
            token TEXT,
            public_id VARCHAR(8),
            email VARCHAR(254)
        );
    """)
    
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS public_id VARCHAR(8)")
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email VARCHAR(254)")
    cursor.execute("""
        UPDATE users
        SET public_id = 'W' || floor(random() * 10)::int::text || '****' || lpad(floor(random() * 100)::int::text, 2, '0')
        WHERE public_id IS NULL OR public_id = ''
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_positions (
            id SERIAL PRIMARY KEY,
            username VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
            symbol VARCHAR(50),
            qty INT,
            avg_price FLOAT,
            side INT
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_orders (
            id SERIAL PRIMARY KEY,
            username VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
            order_id VARCHAR(50),
            symbol VARCHAR(50),
            qty INT,
            side INT,
            order_type INT,
            product_type VARCHAR(20),
            price FLOAT,
            status VARCHAR(20)
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS daily_pnl (
            id SERIAL PRIMARY KEY,
            username VARCHAR(50) REFERENCES users(username) ON DELETE CASCADE,
            date VARCHAR(20),
            pnl FLOAT
        );
    """)


    # Virtual-trading state used by backend/virtual_engine.py.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS saved_pnl_snapshots (
            username VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
            snapshot JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    # Only explicitly saved snapshots are retained in the statement history.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pnl_snapshot_history (
            id SERIAL PRIMARY KEY,
            username VARCHAR(50) NOT NULL REFERENCES users(username) ON DELETE CASCADE,
            date VARCHAR(20) NOT NULL,
            pnl DOUBLE PRECISION NOT NULL,
            total_net_pnl DOUBLE PRECISION NOT NULL,
            snapshot JSONB NOT NULL,
            saved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (username, date)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS temporary_account_overrides (
            username VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
            account_balance DOUBLE PRECISION NOT NULL,
            overall_pnl DOUBLE PRECISION NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS temporary_total_net_pnl_overrides (
            username VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
            total_net_pnl DOUBLE PRECISION NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_funds (
            username VARCHAR(50) PRIMARY KEY REFERENCES users(username) ON DELETE CASCADE,
            available_cash DOUBLE PRECISION NOT NULL DEFAULT 1000000.0,
            used_margin DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    # Extend older installations without dropping existing user state.
    for statement in (
        "ALTER TABLE user_positions ADD COLUMN IF NOT EXISTS net_qty INTEGER",
        "ALTER TABLE user_positions ADD COLUMN IF NOT EXISTS buy_avg DOUBLE PRECISION NOT NULL DEFAULT 0",
        "ALTER TABLE user_positions ADD COLUMN IF NOT EXISTS sell_avg DOUBLE PRECISION NOT NULL DEFAULT 0",
        "ALTER TABLE user_positions ADD COLUMN IF NOT EXISTS expiry VARCHAR(40) NOT NULL DEFAULT ''",
        "ALTER TABLE user_positions ADD COLUMN IF NOT EXISTS created_date VARCHAR(20) NOT NULL DEFAULT ''",
        "ALTER TABLE user_orders ADD COLUMN IF NOT EXISTS type VARCHAR(20) NOT NULL DEFAULT 'BUY'",
        "ALTER TABLE user_orders ADD COLUMN IF NOT EXISTS order_type_text VARCHAR(20) NOT NULL DEFAULT 'MARKET'",
        "ALTER TABLE user_orders ADD COLUMN IF NOT EXISTS product VARCHAR(30) NOT NULL DEFAULT 'INTRADAY'",
        "ALTER TABLE user_orders ADD COLUMN IF NOT EXISTS expiry VARCHAR(40) NOT NULL DEFAULT ''",
        "ALTER TABLE user_orders ADD COLUMN IF NOT EXISTS order_date VARCHAR(20) NOT NULL DEFAULT ''",
        "ALTER TABLE user_orders ADD COLUMN IF NOT EXISTS time VARCHAR(20) NOT NULL DEFAULT ''",
        "ALTER TABLE user_orders ADD COLUMN IF NOT EXISTS realized_pnl DOUBLE PRECISION NOT NULL DEFAULT 0",
        "ALTER TABLE daily_pnl ADD COLUMN IF NOT EXISTS order_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE daily_pnl ADD COLUMN IF NOT EXISTS unrealized_baseline DOUBLE PRECISION NOT NULL DEFAULT 0",
        "ALTER TABLE daily_pnl ADD COLUMN IF NOT EXISTS finalized BOOLEAN NOT NULL DEFAULT FALSE",
    ):
        cursor.execute(statement)
    cursor.execute("""
        UPDATE user_positions
        SET net_qty = CASE WHEN COALESCE(side, 1) < 0 THEN -ABS(COALESCE(qty, 0))
                           ELSE ABS(COALESCE(qty, 0)) END
        WHERE net_qty IS NULL
    """)
    cursor.execute("""
        UPDATE user_positions
        SET buy_avg = COALESCE(NULLIF(avg_price, 0), buy_avg),
            sell_avg = COALESCE(NULLIF(avg_price, 0), sell_avg)
        WHERE buy_avg = 0 OR sell_avg = 0
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS user_positions_username_symbol_uidx
        ON user_positions (username, symbol)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_position_stoploss (
            username VARCHAR(50) NOT NULL REFERENCES users(username) ON DELETE CASCADE,
            symbol VARCHAR(50) NOT NULL,
            stop_price DOUBLE PRECISION NOT NULL,
            trail_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            trail_mode VARCHAR(12) NOT NULL DEFAULT 'points',
            trail_distance DOUBLE PRECISION NOT NULL DEFAULT 0,
            high_watermark DOUBLE PRECISION NOT NULL DEFAULT 0,
            low_watermark DOUBLE PRECISION NOT NULL DEFAULT 0,
            triggered BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (username, symbol)
        )
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS daily_pnl_username_date_uidx
        ON daily_pnl (username, date)
    """)

    conn.commit()
    cursor.close()
    conn.close()

# Initialize database tables on module import
try:
    init_db()
except Exception as e:
    print(f"Database initialization warning: {e}")

class Database:
    def get_user_by_token(self, token: str):
        if not token:
            return None
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE token = %s", (token,))
        user = cursor.fetchone()
        cursor.close()
        conn.close()
        return dict(user) if user else None

    def get_user(self, username: str):
        if not username:
            return None
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(%s)", (username.strip(),))
        user = cursor.fetchone()
        cursor.close()
        conn.close()
        return dict(user) if user else None

    def register_user(self, username: str, password: str, display_name: str = "", client_id: str = ""):
        clean_user = username.strip().lower()
        if not clean_user or not password:
            return {"s": "error", "message": "Username and password are required"}
        
        existing = self.get_user(clean_user)
        if existing:
            return {"s": "error", "message": "Username already exists"}
        
        token = secrets.token_hex(32)
        public_id = f"W{secrets.randbelow(10)}****{secrets.randbelow(100):02d}"
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO users (username, password, display_name, client_id, token, public_id, email) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (clean_user, password if is_password_hash(password) else hash_password(password), display_name or clean_user, client_id or "XH01499", token, public_id, "")
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            cursor.close()
            conn.close()
            return {"s": "error", "message": str(e)}
        
        cursor.close()
        conn.close()
        return {
            "s": "ok",
            "message": "User registered successfully",
            "token": token,
            "user": {
                "username": clean_user,
                "display_name": display_name or clean_user,
                "client_id": client_id or "XH01499",
                "public_id": public_id,
                "email": ""
            }
        }

    def authenticate_user(self, username: str, password: str):
        clean_user = username.strip().lower()
        user = self.get_user(clean_user)
        if not user or not verify_password(password, user["password"]):
            return {"s": "error", "message": "Invalid username or password"}
        
        token = user.get("token") or secrets.token_hex(32)
        if not user.get("token"):
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("UPDATE users SET token = %s WHERE username = %s", (token, clean_user))
            conn.commit()
            cursor.close()
            conn.close()

        return {
            "s": "ok",
            "message": "Login successful",
            "token": token,
            "user": {
                "username": user["username"],
                "display_name": user.get("display_name"),
                "client_id": user.get("client_id"),
                "public_id": user.get("public_id") or "",
                "email": user.get("email") or ""
            }
        }

    def restore_user(self, username: str, token: str, display_name: str = "", client_id: str = ""):
        clean_user = username.strip().lower()
        user = self.get_user(clean_user)
        if user:
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("UPDATE users SET token = %s WHERE username = %s", (token, clean_user))
            conn.commit()
            cursor.close()
            conn.close()
            user["token"] = token
            return user
        else:
            res = self.register_user(clean_user, "autorecoverypassword", display_name, client_id)
            if res["s"] == "ok":
                return self.get_user(clean_user)
        return None

    def update_user_credentials(self, username: str, password: str = "", display_name: str = "", client_id: str = "", email: Optional[str] = None):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        cursor = conn.cursor()
        
        updates = []
        params = []
        if password:
            updates.append("password = %s")
            params.append(password if is_password_hash(password) else hash_password(password))
        if display_name:
            updates.append("display_name = %s")
            params.append(display_name)
        if client_id:
            updates.append("client_id = %s")
            params.append(client_id)
        if email is not None:
            updates.append("email = %s")
            params.append(email.strip().lower())

        if updates:
            params.append(clean_user)
            query = f"UPDATE users SET {', '.join(updates)} WHERE username = %s"
            cursor.execute(query, params)
            conn.commit()
            
        cursor.close()
        conn.close()
        return self.get_user(clean_user)

    def sync_user_state(self, username: str, positions=None, orders=None):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        cursor = conn.cursor()
        
        if positions is not None:
            cursor.execute("DELETE FROM user_positions WHERE username = %s", (clean_user,))
            for p in positions:
                cursor.execute(
                    "INSERT INTO user_positions (username, symbol, qty, avg_price, side) VALUES (%s, %s, %s, %s, %s)",
                    (clean_user, p.get("symbol"), p.get("qty", 0), p.get("avg_price", 0.0), p.get("side", 1))
                )
                
        if orders is not None:
            cursor.execute("DELETE FROM user_orders WHERE username = %s", (clean_user,))
            for o in orders:
                cursor.execute(
                    "INSERT INTO user_orders (username, order_id, symbol, qty, side, order_type, product_type, price, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (clean_user, str(o.get("order_id", "")), o.get("symbol"), o.get("qty", 0), o.get("side", 1), o.get("order_type", 2), o.get("product_type", "INTRADAY"), o.get("price", 0.0), o.get("status", "COMPLETE"))
                )
                
        conn.commit()
        cursor.close()
        conn.close()


    def get_all_users(self):
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT username FROM users ORDER BY username")
                return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    def get_funds(self, username: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO user_funds (username)
                    SELECT username FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username) DO NOTHING
                """, (clean_user,))
                cursor.execute("""
                    SELECT available_cash, used_margin, realized_pnl
                    FROM user_funds WHERE username = %s
                """, (clean_user,))
                row = cursor.fetchone()
                if not row:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
                conn.commit()
                return dict(row)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def update_funds(self, username: str, available_cash: float, used_margin: float, realized_pnl: float):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO user_funds (username, available_cash, used_margin, realized_pnl, updated_at)
                    SELECT username, %s, %s, %s, NOW()
                    FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username) DO UPDATE SET
                        available_cash = EXCLUDED.available_cash,
                        used_margin = EXCLUDED.used_margin,
                        realized_pnl = EXCLUDED.realized_pnl,
                        updated_at = NOW()
                """, (available_cash, used_margin, realized_pnl, clean_user))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def adjust_funds(self, username: str, amount: float, action: str):
        """Atomically add or withdraw virtual cash without allowing a negative balance."""
        clean_user = username.strip().lower()
        if action not in ("deposit", "withdraw"):
            raise ValueError("Invalid virtual funds action")
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                if action == "deposit":
                    cursor.execute("""
                        UPDATE user_funds
                        SET available_cash = available_cash + %s, updated_at = NOW()
                        WHERE LOWER(username) = %s
                    """, (amount, clean_user))
                else:
                    cursor.execute("""
                        UPDATE user_funds
                        SET available_cash = available_cash - %s, updated_at = NOW()
                        WHERE LOWER(username) = %s AND available_cash >= %s
                    """, (amount, clean_user, amount))
                if cursor.rowcount == 0:
                    cursor.execute("SELECT 1 FROM user_funds WHERE LOWER(username) = %s", (clean_user,))
                    if not cursor.fetchone():
                        raise ValueError("Trading account not found")
                    if action == "withdraw":
                        raise ValueError("Insufficient available virtual balance")
                    raise ValueError("Unable to update virtual funds")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reset_funds(self, username: str, capital: float = 1000000.0):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO user_funds (username, available_cash, used_margin, realized_pnl, updated_at)
                    SELECT username, %s, 0, 0, NOW()
                    FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username) DO UPDATE SET
                        available_cash = EXCLUDED.available_cash,
                        used_margin = 0,
                        realized_pnl = 0,
                        updated_at = NOW()
                """, (capital, clean_user))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
                cursor.execute("DELETE FROM user_position_stoploss WHERE LOWER(username) = %s", (clean_user,))
                cursor.execute("DELETE FROM user_positions WHERE LOWER(username) = %s", (clean_user,))
                cursor.execute("DELETE FROM user_orders WHERE LOWER(username) = %s", (clean_user,))
                # Discard only the unsaved live-day PNL state; saved snapshots are separate.
                cursor.execute("DELETE FROM daily_pnl WHERE LOWER(username) = %s", (clean_user,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def save_pnl_snapshot(self, username: str, snapshot: dict):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO saved_pnl_snapshots (username, snapshot, updated_at)
                    SELECT username, %s::jsonb, NOW() FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username) DO UPDATE SET
                        snapshot = EXCLUDED.snapshot, updated_at = NOW()
                """, (json.dumps(snapshot), clean_user))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_saved_pnl_snapshot(self, username: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT snapshot FROM saved_pnl_snapshots WHERE username = %s", (clean_user,))
                row = cursor.fetchone()
                return dict(row["snapshot"]) if row and row.get("snapshot") else None
        finally:
            conn.close()

    def restore_pnl_snapshot(self, username: str, snapshot: dict):
        clean_user = username.strip().lower()
        funds = snapshot.get("funds") or {}
        daily_rows = snapshot.get("daily_pnl") or []
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    UPDATE user_funds
                    SET available_cash = %s, used_margin = %s, realized_pnl = %s, updated_at = NOW()
                    WHERE LOWER(username) = %s
                """, (
                    float(funds.get("available_cash") or 0),
                    float(funds.get("used_margin") or 0),
                    float(funds.get("realized_pnl") or 0),
                    clean_user
                ))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
                cursor.execute("DELETE FROM daily_pnl WHERE LOWER(username) = %s", (clean_user,))
                for item in daily_rows:
                    cursor.execute("""
                        INSERT INTO daily_pnl (username, date, pnl, order_count)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (username, date) DO UPDATE SET
                            pnl = EXCLUDED.pnl, order_count = EXCLUDED.order_count
                    """, (clean_user, str(item.get("date") or ""), float(item.get("pnl") or 0), int(item.get("order_count") or 0)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def set_temporary_account_override_for_display_name(
        self, display_name: str, account_balance: float, overall_pnl: float, expires_at
    ):
        """Persist a short-lived account-value override for one uniquely matched user."""
        clean_name = display_name.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT username FROM users
                    WHERE LOWER(username) = %s OR LOWER(COALESCE(display_name, '')) = %s
                    ORDER BY username LIMIT 2
                """, (clean_name, clean_name))
                matches = cursor.fetchall()
                if len(matches) != 1:
                    raise ValueError(
                        f"Expected exactly one account matching '{display_name}', found {len(matches)}"
                    )
                username = matches[0]["username"]
                cursor.execute("""
                    INSERT INTO temporary_account_overrides
                        (username, account_balance, overall_pnl, expires_at, created_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (username) DO UPDATE SET
                        account_balance = EXCLUDED.account_balance,
                        overall_pnl = EXCLUDED.overall_pnl,
                        expires_at = EXCLUDED.expires_at,
                        created_at = NOW()
                """, (username, float(account_balance), float(overall_pnl), expires_at))
            conn.commit()
            return username
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def set_temporary_total_net_pnl_for_display_name(
        self, display_name: str, total_net_pnl: float, expires_at
    ):
        """Set an expiring Total Net PNL display override for one uniquely matched user."""
        clean_name = display_name.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT username FROM users
                    WHERE LOWER(username) = %s OR LOWER(COALESCE(display_name, '')) = %s
                    ORDER BY username LIMIT 2
                """, (clean_name, clean_name))
                matches = cursor.fetchall()
                if len(matches) != 1:
                    raise ValueError(
                        f"Expected exactly one account matching '{display_name}', found {len(matches)}"
                    )
                username = matches[0]["username"]
                cursor.execute("""
                    INSERT INTO temporary_total_net_pnl_overrides
                        (username, total_net_pnl, expires_at, created_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (username) DO UPDATE SET
                        total_net_pnl = EXCLUDED.total_net_pnl,
                        expires_at = EXCLUDED.expires_at,
                        created_at = NOW()
                """, (username, float(total_net_pnl), expires_at))
            conn.commit()
            return username
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_temporary_account_override(self, username: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT account_balance, overall_pnl, expires_at
                    FROM temporary_account_overrides
                    WHERE LOWER(username) = %s AND expires_at > NOW()
                """, (clean_user,))
                row = cursor.fetchone()
                return dict(row) if row else None
        finally:
            conn.close()

    def get_positions(self, username: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, username, symbol, qty, avg_price, side, net_qty,
                           buy_avg, sell_avg, expiry, created_date
                    FROM user_positions
                    WHERE LOWER(username) = %s
                    ORDER BY id
                """, (clean_user,))
                rows = [dict(row) for row in cursor.fetchall()]
            positions = []
            for row in rows:
                net_qty = row.get("net_qty")
                if net_qty is None:
                    net_qty = abs(int(row.get("qty") or 0)) * (-1 if int(row.get("side") or 1) < 0 else 1)
                row["net_qty"] = int(net_qty)
                row["side"] = "BUY" if row["net_qty"] > 0 else "SELL"
                row["buy_avg"] = float(row.get("buy_avg") or row.get("avg_price") or 0)
                row["sell_avg"] = float(row.get("sell_avg") or row.get("avg_price") or 0)
                row["expiry"] = row.get("expiry") or ""
                row["created_date"] = row.get("created_date") or ""
                positions.append(row)
            return positions
        finally:
            conn.close()

    def save_position(self, username: str, position: dict):
        clean_user = username.strip().lower()
        symbol = position.get("symbol")
        if not symbol:
            raise ValueError("Position symbol is required")
        net_qty = int(position.get("net_qty", 0))
        avg_price = float(position.get("buy_avg") or position.get("sell_avg") or 0)
        legacy_side = 1 if net_qty >= 0 else -1
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO user_positions
                        (username, symbol, qty, avg_price, side, net_qty, buy_avg, sell_avg, expiry, created_date)
                    SELECT username, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username, symbol) DO UPDATE SET
                        qty = EXCLUDED.qty,
                        avg_price = EXCLUDED.avg_price,
                        side = EXCLUDED.side,
                        net_qty = EXCLUDED.net_qty,
                        buy_avg = EXCLUDED.buy_avg,
                        sell_avg = EXCLUDED.sell_avg,
                        expiry = EXCLUDED.expiry,
                        created_date = EXCLUDED.created_date
                """, (
                    symbol, abs(net_qty), avg_price, legacy_side, net_qty,
                    float(position.get("buy_avg") or 0), float(position.get("sell_avg") or 0),
                    position.get("expiry") or "", position.get("created_date") or "",
                    clean_user
                ))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def delete_position(self, username: str, symbol: str):
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("DELETE FROM user_positions WHERE LOWER(username) = %s AND symbol = %s",
                               (username.strip().lower(), symbol))
                cursor.execute("DELETE FROM user_position_stoploss WHERE LOWER(username) = %s AND symbol = %s",
                               (username.strip().lower(), symbol))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


    def get_position_stoploss(self, username: str, symbol: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT stop_price, trail_enabled, trail_mode, trail_distance,
                           high_watermark, low_watermark, triggered
                    FROM user_position_stoploss
                    WHERE LOWER(username) = %s AND symbol = %s
                """, (clean_user, symbol))
                row = cursor.fetchone()
                return dict(row) if row else None
        finally:
            conn.close()

    def save_position_stoploss(self, username: str, symbol: str, config: dict):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO user_position_stoploss
                        (username, symbol, stop_price, trail_enabled, trail_mode,
                         trail_distance, high_watermark, low_watermark, triggered, updated_at)
                    SELECT username, %s, %s, %s, %s, %s, %s, %s, FALSE, NOW()
                    FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username, symbol) DO UPDATE SET
                        stop_price = EXCLUDED.stop_price,
                        trail_enabled = EXCLUDED.trail_enabled,
                        trail_mode = EXCLUDED.trail_mode,
                        trail_distance = EXCLUDED.trail_distance,
                        high_watermark = EXCLUDED.high_watermark,
                        low_watermark = EXCLUDED.low_watermark,
                        triggered = FALSE,
                        updated_at = NOW()
                """, (symbol, config["stop_price"], config["trail_enabled"],
                      config["trail_mode"], config["trail_distance"],
                      config["high_watermark"], config["low_watermark"], clean_user))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_active_position_stoplosses(self):
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT s.username, s.symbol, s.stop_price, s.trail_enabled,
                           s.trail_mode, s.trail_distance, s.high_watermark,
                           s.low_watermark, s.triggered, p.net_qty
                    FROM user_position_stoploss s
                    JOIN user_positions p
                      ON LOWER(p.username) = LOWER(s.username) AND p.symbol = s.symbol
                    WHERE COALESCE(p.net_qty, 0) <> 0 AND s.triggered = FALSE
                """)
                return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    def update_position_stoploss_state(self, username: str, symbol: str, stop_price: float,
                                       high_watermark: float, low_watermark: float):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    UPDATE user_position_stoploss
                    SET stop_price = %s, high_watermark = %s, low_watermark = %s,
                        updated_at = NOW()
                    WHERE LOWER(username) = %s AND symbol = %s AND triggered = FALSE
                """, (stop_price, high_watermark, low_watermark, clean_user, symbol))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def claim_position_stoploss_trigger(self, username: str, symbol: str) -> bool:
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    UPDATE user_position_stoploss SET triggered = TRUE, updated_at = NOW()
                    WHERE LOWER(username) = %s AND symbol = %s AND triggered = FALSE
                """, (clean_user, symbol))
                claimed = cursor.rowcount == 1
            conn.commit()
            return claimed
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def release_position_stoploss_trigger(self, username: str, symbol: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    UPDATE user_position_stoploss SET triggered = FALSE, updated_at = NOW()
                    WHERE LOWER(username) = %s AND symbol = %s
                """, (clean_user, symbol))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def delete_position_stoploss(self, username: str, symbol: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("DELETE FROM user_position_stoploss WHERE LOWER(username) = %s AND symbol = %s",
                               (clean_user, symbol))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def add_order(self, username: str, order: dict):
        clean_user = username.strip().lower()
        side_text = str(order.get("side") or order.get("type") or "BUY").upper()
        side_num = 1 if side_text == "BUY" else -1
        order_type_text = str(order.get("order_type") or "MARKET").upper()
        order_type_num = 2 if order_type_text == "MARKET" else 1
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO user_orders
                        (username, order_id, symbol, qty, side, order_type, product_type,
                         price, status, type, order_type_text, product, expiry, order_date,
                         time, realized_pnl)
                    SELECT username, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    FROM users WHERE LOWER(username) = %s
                """, (
                    str(order.get("id") or order.get("order_id") or ""),
                    order.get("symbol"), int(order.get("qty") or 0), side_num, order_type_num,
                    str(order.get("product") or "INTRADAY"), float(order.get("price") or 0),
                    str(order.get("status") or "FILLED"), side_text, order_type_text,
                    str(order.get("product") or "INTRADAY"), str(order.get("expiry") or ""),
                    str(order.get("order_date") or ""), str(order.get("time") or ""),
                    float(order.get("realized_pnl") or order.get("pnl") or 0), clean_user
                ))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_orders(self, username: str, today_only: bool = False):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                query = """
                    SELECT id, order_id, symbol, qty, side, order_type, product_type,
                           price, status, type, order_type_text, product, expiry, order_date,
                           time, realized_pnl
                    FROM user_orders WHERE LOWER(username) = %s
                """
                params = [clean_user]
                if today_only:
                    from datetime import datetime, timezone, timedelta
                    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
                    query += " AND order_date = %s"
                    params.append(today)
                query += " ORDER BY id DESC"
                cursor.execute(query, params)
                rows = [dict(row) for row in cursor.fetchall()]
            orders = []
            for row in rows:
                row["id"] = row.get("order_id") or str(row.get("id"))
                row["side"] = row.get("type") or ("BUY" if int(row.get("side") or 1) > 0 else "SELL")
                row["type"] = row["side"]
                row["order_type"] = row.get("order_type_text") or ("MARKET" if int(row.get("order_type") or 2) == 2 else "LIMIT")
                row["product"] = row.get("product") or row.get("product_type") or "INTRADAY"
                orders.append(row)
            return orders
        finally:
            conn.close()

    def get_daily_pnl_record(self, username: str, date: str):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT date, pnl, order_count, unrealized_baseline, finalized
                    FROM daily_pnl WHERE LOWER(username) = %s AND date = %s
                """, (clean_user, date))
                row = cursor.fetchone()
                return dict(row) if row else None
        finally:
            conn.close()

    def save_daily_pnl_for_day(self, username: str, date: str, pnl: float,
                               order_count: int = 0, unrealized_baseline: float = 0.0,
                               finalized: bool = False):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO daily_pnl
                        (username, date, pnl, order_count, unrealized_baseline, finalized)
                    SELECT username, %s, %s, %s, %s, %s
                    FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username, date) DO UPDATE SET
                        pnl = CASE WHEN daily_pnl.finalized THEN daily_pnl.pnl ELSE EXCLUDED.pnl END,
                        order_count = CASE WHEN daily_pnl.finalized THEN daily_pnl.order_count ELSE EXCLUDED.order_count END,
                        unrealized_baseline = CASE WHEN daily_pnl.finalized THEN daily_pnl.unrealized_baseline ELSE EXCLUDED.unrealized_baseline END,
                        finalized = daily_pnl.finalized OR EXCLUDED.finalized
                """, (date, pnl, order_count, unrealized_baseline, finalized, clean_user))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def record_daily_pnl(self, username: str, date: str, pnl: float, order_count: int = 0):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO daily_pnl (username, date, pnl, order_count)
                    SELECT username, %s, %s, %s FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username, date) DO UPDATE SET
                        pnl = CASE WHEN daily_pnl.finalized THEN daily_pnl.pnl ELSE EXCLUDED.pnl END,
                        order_count = CASE WHEN daily_pnl.finalized THEN daily_pnl.order_count ELSE EXCLUDED.order_count END
                """, (date, pnl, order_count, clean_user))
                if cursor.rowcount == 0:
                    raise ValueError(f"Trading account not found for user '{clean_user}'")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def save_manual_pnl_snapshot(self, username: str, date: str, pnl: float, snapshot: dict):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO pnl_snapshot_history (username, date, pnl, total_net_pnl, snapshot, saved_at)
                    SELECT username, %s, %s,
                        COALESCE((SELECT SUM(pnl) FROM pnl_snapshot_history WHERE LOWER(username) = %s AND date <> %s), 0) + %s,
                        %s::jsonb, NOW()
                    FROM users WHERE LOWER(username) = %s
                    ON CONFLICT (username, date) DO UPDATE SET
                        pnl = EXCLUDED.pnl,
                        total_net_pnl = COALESCE((
                            SELECT SUM(pnl) FROM pnl_snapshot_history
                            WHERE LOWER(username) = %s AND date <> %s
                        ), 0) + EXCLUDED.pnl,
                        snapshot = EXCLUDED.snapshot,
                        saved_at = NOW()
                """, (date, pnl, clean_user, date, pnl, json.dumps(snapshot), clean_user, clean_user, date))
                if cursor.rowcount == 0:
                    raise ValueError("Trading account not found")
                cursor.execute("""
                    UPDATE pnl_snapshot_history h
                    SET total_net_pnl = (
                        SELECT COALESCE(SUM(h2.pnl), 0)
                        FROM pnl_snapshot_history h2
                        WHERE LOWER(h2.username) = LOWER(h.username)
                          AND h2.date <= h.date
                    )
                    WHERE LOWER(h.username) = %s
                """, (clean_user,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_manual_pnl_snapshot_history(self, username: str, days_limit: int = 365):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT date, pnl, total_net_pnl, saved_at
                    FROM pnl_snapshot_history
                    WHERE LOWER(username) = %s
                    ORDER BY date DESC LIMIT %s
                """, (clean_user, days_limit))
                return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    def get_total_net_pnl(self, username: str) -> float:
        clean_user = username.strip().lower()
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT total_net_pnl
                    FROM temporary_total_net_pnl_overrides
                    WHERE LOWER(username) = %s
                      AND total_net_pnl IS NOT NULL
                      AND expires_at > NOW()
                """, (clean_user,))
                override = cursor.fetchone()
                if override and override.get("total_net_pnl") is not None:
                    return round(float(override["total_net_pnl"]), 2)
                cursor.execute(
                    "SELECT COALESCE(SUM(pnl), 0) AS total FROM pnl_snapshot_history WHERE LOWER(username) = %s",
                    (clean_user,)
                )
                row = cursor.fetchone() or {}
                return round(float(row.get("total") or 0), 2)
        finally:
            conn.close()

    def get_daily_pnl_history(self, username: str, days_limit: int = 365):
        clean_user = username.strip().lower()
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT date, pnl FROM daily_pnl WHERE username = %s ORDER BY date DESC LIMIT %s", (clean_user, days_limit))
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return [dict(r) for r in rows]

db = Database()
