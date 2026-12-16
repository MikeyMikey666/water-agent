import sqlite3
from datetime import datetime, date

DB_PATH = "water_agent.db"


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            weight_kg REAL,
            daily_goal_ml INTEGER DEFAULT 2000,
            has_medical_restriction INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS water_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            beverage TEXT,
            amount_ml INTEGER,
            is_estimated INTEGER DEFAULT 0,
            is_proactive INTEGER DEFAULT 1,
            created_at TEXT
        )
    """)

    conn.commit()
    conn.close()


def ensure_user(user_id: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    if not cur.fetchone():
        cur.execute(
            "INSERT INTO users (user_id, daily_goal_ml, created_at) VALUES (?, ?, ?)",
            (user_id, 2000, datetime.now().isoformat()),
        )
        conn.commit()
    conn.close()


def set_weight_and_goal(user_id: str, weight_kg: float):
    # 基礎估算：每公斤約 30ml，並遵守單日上限安全閥 4,000ml
    raw_goal = int(round(weight_kg * 30))
    safe_goal = min(max(raw_goal, 1000), 4000)

    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET weight_kg = ?, daily_goal_ml = ? WHERE user_id = ?",
        (weight_kg, safe_goal, user_id),
    )
    conn.commit()
    conn.close()
    return raw_goal, safe_goal


def set_medical_restriction(user_id: str, restricted: bool):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET has_medical_restriction = ? WHERE user_id = ?",
        (1 if restricted else 0, user_id),
    )
    conn.commit()
    conn.close()


def add_water_log(user_id: str, beverage: str, amount_ml: int, is_estimated: bool, is_proactive: bool = True):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO water_logs (user_id, beverage, amount_ml, is_estimated, is_proactive, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            beverage,
            amount_ml,
            1 if is_estimated else 0,
            1 if is_proactive else 0,
            datetime.now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()


def undo_last_log(user_id: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, beverage, amount_ml FROM water_logs WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (user_id,),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        return None

    cur.execute("DELETE FROM water_logs WHERE id = ?", (row["id"],))
    conn.commit()
    conn.close()
    return dict(row)


def get_today_summary(user_id: str):
    today_prefix = date.today().isoformat()
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        "SELECT weight_kg, daily_goal_ml, has_medical_restriction FROM users WHERE user_id = ?",
        (user_id,),
    )
    user = cur.fetchone()

    cur.execute(
        """
        SELECT COALESCE(SUM(amount_ml), 0) AS total_ml, COUNT(*) AS log_count
        FROM water_logs
        WHERE user_id = ? AND created_at LIKE ?
        """,
        (user_id, f"{today_prefix}%"),
    )
    stats = cur.fetchone()
    conn.close()

    goal = user["daily_goal_ml"] if user else 2000
    total = stats["total_ml"] if stats else 0
    remaining = max(goal - total, 0)

    return {
        "weight_kg": user["weight_kg"] if user else None,
        "daily_goal_ml": goal,
        "has_medical_restriction": bool(user["has_medical_restriction"]) if user else False,
        "total_ml": total,
        "remaining_ml": remaining,
        "log_count": stats["log_count"] if stats else 0,
    }