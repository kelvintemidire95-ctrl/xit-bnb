"""
XIT BNB — database.py
SQLite persistence layer. Monetary values are stored as integer wei.
1 BNB = 1_000_000_000_000_000_000 wei. No floats are used for ledger math.

Legacy SQL column/setting names ending in _nano are retained for compatibility
with the existing web.py API; their values now represent wei, not wei.
Use a NEW database file for XIT BNB. Do not reuse a database containing BNB balances.
"""
import os
import json
import sqlite3
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

DB_PATH = os.environ.get("DB_PATH", "xit_bnb.db")
WEI_PER_BNB = 1_000_000_000_000_000_000
# Compatibility alias: legacy callers import NANO; this now means wei per BNB.
NANO = WEI_PER_BNB


class BizError(Exception):
    """Clean business-rule failure (mapped to a JSON error, never a stack trace)."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
#  Connection helpers
# --------------------------------------------------------------------------- #

def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def tx():
    """Atomic immediate transaction (single-writer, rollback on failure)."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def q(sql, params=(), one=False):
    conn = get_conn()
    try:
        cur = conn.execute(sql, params)
        rows = cur.fetchall()
    finally:
        conn.close()
    if one:
        return rows[0] if rows else None
    return rows


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_in(tz_name):
    try:
        return datetime.now(ZoneInfo(tz_name)).date()
    except Exception:
        return datetime.now(ZoneInfo("Africa/Lagos")).date()


def d(row):
    return dict(row) if row is not None else None


def dl(rows):
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
#  Default settings (seeded once; overridable by admin at runtime)
# --------------------------------------------------------------------------- #

DEFAULTS = {
    "app_name": "XIT BNB",
    "tagline": "Complete tasks. Earn BNB.",
    "task_default_reward_nano": "100000000000000",
    "referral_reward_nano": "50000000000000",
    "referral_min_tasks": "1",
    "min_withdrawal_nano": "1000000000000000",
    "withdrawal_fee_nano": "0",
    "min_approved_tasks": "2",
    "withdrawal_enabled": "1",
    "withdrawal_start": "17:00",
    "withdrawal_end": "18:00",
    "withdrawal_timezone": "Africa/Lagos",
    "membership_monitor_enabled": "1",
    "membership_monitor_delay_hours": "6",
    "streak_enabled": "1",
    "force_join_enabled": "1",
    "force_join_channel": os.environ.get("FORCE_JOIN_CHANNEL", "@TGCRYPTOUPDATEZ"),
    "force_join_channels": os.environ.get(
        "FORCE_JOIN_CHANNELS",
        "@TGCRYPTOUPDATEZ,@CROWNOFFICIALS1,@TGCRYPTOUPDATEZZ"),
    "payout_channel": os.environ.get("PAYOUT_CHANNEL", "@CROWNOFFICIALS1"),
    "support_username": os.environ.get("SUPPORT_USERNAME", "@TGCRYPTOUPDATEZZ"),
    "promote_contact": os.environ.get("PROMOTE_CONTACT", "@flashdevi"),
}


# --------------------------------------------------------------------------- #
#  Schema
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    photo_url TEXT,
    balance_nano INTEGER NOT NULL DEFAULT 0,
    total_earned_nano INTEGER NOT NULL DEFAULT 0,
    total_withdrawn_nano INTEGER NOT NULL DEFAULT 0,
    referral_earnings_nano INTEGER NOT NULL DEFAULT 0,
    wallet_address TEXT,
    referred_by INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    last_seen_at TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT,
    instructions TEXT,
    type TEXT NOT NULL,
    reward_nano INTEGER NOT NULL,
    url TEXT,
    telegram_target TEXT,
    proof_required INTEGER NOT NULL DEFAULT 0,
    verification_method TEXT NOT NULL DEFAULT 'telegram',
    max_completions INTEGER NOT NULL DEFAULT 0,
    current_completions INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    featured INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS task_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    proof_mime TEXT,
    proof_data BLOB,
    proof_filename TEXT,
    comment TEXT,
    rejection_reason TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    UNIQUE(task_id, user_id)
);

CREATE TABLE IF NOT EXISTS task_completions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    submission_id INTEGER,
    reward_nano INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(task_id, user_id)
);

CREATE TABLE IF NOT EXISTS telegram_memberships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_ref TEXT NOT NULL,
    task_id INTEGER,
    completion_id INTEGER,
    reward_nano INTEGER NOT NULL DEFAULT 0,
    monitor_after TEXT NOT NULL,
    checked_at TEXT,
    status TEXT NOT NULL DEFAULT 'monitoring',
    reversed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS membership_violations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    membership_id INTEGER NOT NULL UNIQUE,
    task_id INTEGER,
    completion_id INTEGER,
    reward_nano INTEGER NOT NULL,
    reversed_nano INTEGER NOT NULL DEFAULT 0,
    outstanding_nano INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending',
    reward_nano INTEGER NOT NULL DEFAULT 0,
    rewarded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    qualified_at TEXT
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    amount_nano INTEGER NOT NULL,
    balance_before_nano INTEGER NOT NULL,
    balance_after_nano INTEGER NOT NULL,
    reference TEXT,
    meta TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    amount_nano INTEGER NOT NULL,
    fee_nano INTEGER NOT NULL DEFAULT 0,
    net_nano INTEGER NOT NULL,
    wallet_address TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reject_reason TEXT,
    tx_hash TEXT,
    manual INTEGER NOT NULL DEFAULT 0,
    processed_by INTEGER,
    processed_at TEXT,
    receipt_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS withdrawal_proofs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    withdrawal_id INTEGER NOT NULL,
    filename TEXT,
    mime TEXT,
    data BLOB,
    uploaded_by INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    read INTEGER NOT NULL DEFAULT 0,
    telegram_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_bonus_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    reward_nano INTEGER NOT NULL,
    max_winners INTEGER NOT NULL DEFAULT 0,
    current_winners INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_bonus_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    reward_nano INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(code_id, user_id)
);

CREATE TABLE IF NOT EXISTS streaks (
    user_id INTEGER PRIMARY KEY,
    current_streak INTEGER NOT NULL DEFAULT 0,
    longest_streak INTEGER NOT NULL DEFAULT 0,
    last_claim_date TEXT
);

CREATE TABLE IF NOT EXISTS announcements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS support_conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'open',
    admin_unread INTEGER NOT NULL DEFAULT 0,
    user_unread INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS support_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    sender_role TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    details TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS blob_store (
    key TEXT PRIMARY KEY,
    mime TEXT,
    data BLOB,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tx_user ON transactions(user_id, id);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, read);
CREATE INDEX IF NOT EXISTS idx_sub_status ON task_submissions(status);
CREATE INDEX IF NOT EXISTS idx_comp_user ON task_completions(user_id);
CREATE INDEX IF NOT EXISTS idx_wd_user ON withdrawals(user_id, status);
CREATE INDEX IF NOT EXISTS idx_wd_status ON withdrawals(status);
CREATE INDEX IF NOT EXISTS idx_ref_referrer ON referrals(referrer_id);
CREATE INDEX IF NOT EXISTS idx_sup_msgs ON support_messages(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_mem_due ON telegram_memberships(status, monitor_after);
CREATE INDEX IF NOT EXISTS idx_audit_time ON admin_audit_logs(id);
"""


def init_db():
    conn = get_conn()
    try:
        conn.executescript(SCHEMA)
        for k, v in DEFAULTS.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?,?)", (k, v))
        # No BNB-to-BNB database migration is performed; use a fresh XIT BNB database.
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
#  Settings
# --------------------------------------------------------------------------- #

def get_settings():
    rows = q("SELECT key, value FROM settings")
    out = dict(DEFAULTS)
    out.update({r["key"]: r["value"] for r in rows})
    return out


def set_setting(key, value):
    with tx() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def get_setting(key, default=""):
    r = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return r["value"] if r else DEFAULTS.get(key, default)


# --------------------------------------------------------------------------- #
#  Logo (stored in DB — no filesystem folders)
# --------------------------------------------------------------------------- #

def set_logo(mime, data):
    with tx() as conn:
        conn.execute(
            "INSERT INTO blob_store (key, mime, data, updated_at) VALUES ('logo',?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET mime=excluded.mime, data=excluded.data, updated_at=excluded.updated_at",
            (mime, data, now()),
        )


def get_logo():
    return q("SELECT mime, data, updated_at FROM blob_store WHERE key='logo'", one=True)


def delete_logo():
    with tx() as conn:
        conn.execute("DELETE FROM blob_store WHERE key='logo'")


# --------------------------------------------------------------------------- #
#  Users
# --------------------------------------------------------------------------- #

def upsert_telegram_user(u):
    """Insert or refresh a Telegram user. Returns (user_dict, created_bool)."""
    tid = int(u["id"])
    existing = q("SELECT telegram_id FROM users WHERE telegram_id=?", (tid,), one=True)
    created = existing is None
    with tx() as conn:
        if created:
            conn.execute(
                "INSERT INTO users (telegram_id, username, first_name, last_name, photo_url, created_at, last_seen_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (tid, u.get("username"), u.get("first_name"), u.get("last_name"),
                 u.get("photo_url"), now(), now()),
            )
        else:
            conn.execute(
                "UPDATE users SET username=?, first_name=?, last_name=?, photo_url=COALESCE(?, photo_url), last_seen_at=? "
                "WHERE telegram_id=?",
                (u.get("username"), u.get("first_name"), u.get("last_name"),
                 u.get("photo_url"), now(), tid),
            )
    return get_user(tid), created


def get_user(tid):
    return d(q("SELECT * FROM users WHERE telegram_id=?", (int(tid),), one=True))


def search_users(term, limit=30, offset=0):
    term = (term or "").strip()
    if term:
        like = f"%{term}%"
        return dl(q(
            "SELECT * FROM users WHERE CAST(telegram_id AS TEXT) LIKE ? OR username LIKE ? "
            "OR first_name LIKE ? OR last_name LIKE ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (like, like, like, like, limit, offset)))
    return dl(q("SELECT * FROM users ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset)))


def set_user_status(tid, status):
    with tx() as conn:
        conn.execute("UPDATE users SET status=? WHERE telegram_id=?", (status, int(tid)))


def completed_tasks_count(tid):
    r = q("SELECT COUNT(*) c FROM task_completions WHERE user_id=?", (int(tid),), one=True)
    return r["c"]


def pending_submissions_count(tid):
    r = q("SELECT COUNT(*) c FROM task_submissions WHERE user_id=? AND status='pending'", (int(tid),), one=True)
    return r["c"]


# --------------------------------------------------------------------------- #
#  Balance engine (INTEGER wei, atomic, ledger for every movement)
# --------------------------------------------------------------------------- #

EARNING_TYPES = {"TASK_REWARD", "REFERRAL_REWARD", "BONUS", "MANUAL_CREDIT", "OTHER"}


def apply_balance(conn, user_id, delta, tx_type, reference=None, meta=None):
    """Apply a signed wei delta inside an open transaction. Never goes negative."""
    row = conn.execute("SELECT balance_nano FROM users WHERE telegram_id=?", (int(user_id),)).fetchone()
    if row is None:
        raise BizError("user_not_found", "User not found.")
    before = int(row["balance_nano"])
    after = before + int(delta)
    if after < 0:
        raise BizError("insufficient_funds", "Insufficient balance.")
    cur = conn.execute(
        "UPDATE users SET balance_nano=? WHERE telegram_id=? AND balance_nano=?",
        (after, int(user_id), before))
    if cur.rowcount != 1:
        raise BizError("balance_conflict", "Balance changed concurrently, retry.")
    if delta > 0 and tx_type in EARNING_TYPES:
        conn.execute("UPDATE users SET total_earned_nano=total_earned_nano+? WHERE telegram_id=?",
                     (int(delta), int(user_id)))
        if tx_type == "REFERRAL_REWARD":
            conn.execute("UPDATE users SET referral_earnings_nano=referral_earnings_nano+? WHERE telegram_id=?",
                         (int(delta), int(user_id)))
    conn.execute(
        "INSERT INTO transactions (user_id, type, amount_nano, balance_before_nano, balance_after_nano, reference, meta, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (int(user_id), tx_type, int(delta), before, after, reference, meta, now()))
    return before, after


def adjust_balance_manual(admin_id, user_id, delta, reason):
    with tx() as conn:
        before, after = apply_balance(
            conn, user_id, delta,
            "MANUAL_CREDIT" if delta > 0 else "MANUAL_DEBIT",
            reference=f"admin:{admin_id}", meta=json.dumps({"reason": reason}))
        audit_conn(conn, admin_id, "BALANCE_CREDIT" if delta > 0 else "BALANCE_DEBIT",
                   str(user_id), f"{delta} wei | {reason} | {before} -> {after}")
        add_notification_conn(conn, user_id, "balance",
                              "Balance updated",
                              f"An administrator adjusted your balance by {abs(delta)/NANO:g} BNB. Reason: {reason}")
    return before, after


def list_transactions(user_id, limit=50, offset=0):
    return dl(q("SELECT * FROM transactions WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                (int(user_id), limit, offset)))


# --------------------------------------------------------------------------- #
#  Streaks
# --------------------------------------------------------------------------- #

def touch_streak(user_id, tz_name="Africa/Lagos"):
    today = today_in(tz_name).isoformat()
    with tx() as conn:
        row = conn.execute("SELECT * FROM streaks WHERE user_id=?", (int(user_id),)).fetchone()
        if row is None:
            conn.execute("INSERT INTO streaks (user_id, current_streak, longest_streak, last_claim_date) VALUES (?,?,?,?)",
                         (int(user_id), 1, 1, today))
            return {"current_streak": 1, "longest_streak": 1, "last_claim_date": today}
        if row["last_claim_date"] == today:
            return dict(row)
        yesterday = (today_in(tz_name) - timedelta(days=1)).isoformat()
        cur = 1 if row["last_claim_date"] != yesterday else int(row["current_streak"]) + 1
        longest = max(cur, int(row["longest_streak"]))
        conn.execute("UPDATE streaks SET current_streak=?, longest_streak=?, last_claim_date=? WHERE user_id=?",
                     (cur, longest, today, int(user_id)))
        return {"current_streak": cur, "longest_streak": longest, "last_claim_date": today}


def get_streak(user_id):
    return d(q("SELECT * FROM streaks WHERE user_id=?", (int(user_id),), one=True)) or \
        {"current_streak": 0, "longest_streak": 0, "last_claim_date": None}


# --------------------------------------------------------------------------- #
#  Tasks
# --------------------------------------------------------------------------- #

TASK_TYPES = ("telegram_channel", "telegram_group", "whatsapp", "website", "social_media", "custom_proof")


def create_task(data, admin_id):
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, description, instructions, type, reward_nano, url, telegram_target, "
            "proof_required, verification_method, max_completions, expires_at, active, featured, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (data["title"], data.get("description", ""), data.get("instructions", ""), data["type"],
             int(data["reward_nano"]), data.get("url", ""), data.get("telegram_target", ""),
             1 if data.get("proof_required") else 0, data.get("verification_method", "telegram"),
             int(data.get("max_completions") or 0), data.get("expires_at") or None,
             1 if data.get("active", True) else 0, 1 if data.get("featured") else 0,
             int(admin_id), now()))
        task_id = cur.lastrowid
        audit_conn(conn, admin_id, "TASK_CREATED", f"task:{task_id}", data["title"])
        return task_id


def update_task(task_id, data, admin_id):
    with tx() as conn:
        conn.execute(
            "UPDATE tasks SET title=?, description=?, instructions=?, type=?, reward_nano=?, url=?, telegram_target=?, "
            "proof_required=?, verification_method=?, max_completions=?, expires_at=?, active=?, featured=?, updated_at=? "
            "WHERE id=?",
            (data["title"], data.get("description", ""), data.get("instructions", ""), data["type"],
             int(data["reward_nano"]), data.get("url", ""), data.get("telegram_target", ""),
             1 if data.get("proof_required") else 0, data.get("verification_method", "telegram"),
             int(data.get("max_completions") or 0), data.get("expires_at") or None,
             1 if data.get("active") else 0, 1 if data.get("featured") else 0, now(), int(task_id)))
        audit_conn(conn, admin_id, "TASK_EDITED", f"task:{task_id}", data["title"])


def set_task_active(task_id, active, admin_id):
    with tx() as conn:
        conn.execute("UPDATE tasks SET active=?, updated_at=? WHERE id=?",
                     (1 if active else 0, now(), int(task_id)))
        audit_conn(conn, admin_id, "TASK_EDITED", f"task:{task_id}", "activated" if active else "deactivated")


def delete_task(task_id, admin_id):
    row = q("SELECT current_completions, title FROM tasks WHERE id=?", (int(task_id),), one=True)
    if not row:
        raise BizError("not_found", "Task not found.")
    if row["current_completions"] > 0:
        raise BizError("has_completions", "Task already has completions. Deactivate it instead of deleting.")
    with tx() as conn:
        conn.execute("DELETE FROM task_submissions WHERE task_id=?", (int(task_id),))
        conn.execute("DELETE FROM tasks WHERE id=?", (int(task_id),))
        audit_conn(conn, admin_id, "TASK_DELETED", f"task:{task_id}", row["title"])


def get_task(task_id):
    return d(q("SELECT * FROM tasks WHERE id=?", (int(task_id),), one=True))


def list_tasks_admin():
    return dl(q("SELECT * FROM tasks ORDER BY id DESC"))


def user_submission_map(user_id):
    rows = q("SELECT task_id, status, rejection_reason FROM task_submissions WHERE user_id=?", (int(user_id),))
    return {r["task_id"]: {"status": r["status"], "reason": r["rejection_reason"]} for r in rows}


def list_tasks_for_user(user_id):
    subs = user_submission_map(user_id)
    done = {r["task_id"] for r in q("SELECT task_id FROM task_completions WHERE user_id=?", (int(user_id),))}
    rows = q("SELECT * FROM tasks WHERE active=1 AND (expires_at IS NULL OR expires_at > ?) ORDER BY featured DESC, id DESC", (now(),))
    out = []
    for r in rows:
        item = dict(r)
        item["completed"] = r["id"] in done
        item["submission"] = subs.get(r["id"])
        full = r["max_completions"] > 0 and r["current_completions"] >= r["max_completions"]
        item["full"] = full
        out.append(item)
    return out


def featured_tasks_for_user(user_id, limit=3):
    tasks = [t for t in list_tasks_for_user(user_id) if not t["completed"] and not t["full"]]
    feats = [t for t in tasks if t["featured"]]
    return (feats or tasks)[:limit]


def expire_tasks():
    with tx() as conn:
        cur = conn.execute("UPDATE tasks SET active=0 WHERE active=1 AND expires_at IS NOT NULL AND expires_at <= ?", (now(),))
        return cur.rowcount


def complete_task(conn, task, user_id, submission_id=None):
    """Idempotent task reward: UNIQUE(task_id,user_id) + slot guard + ledger + referral qualify."""
    task_id, reward = task["id"], int(task["reward_nano"])
    dup = conn.execute("SELECT 1 FROM task_completions WHERE task_id=? AND user_id=?",
                       (task_id, int(user_id))).fetchone()
    if dup:
        raise BizError("already_completed", "Task already completed.")
    if task["max_completions"]:
        cur = conn.execute(
            "UPDATE tasks SET current_completions=current_completions+1 WHERE id=? AND current_completions < max_completions",
            (task_id,))
    else:
        cur = conn.execute("UPDATE tasks SET current_completions=current_completions+1 WHERE id=?", (task_id,))
    if cur.rowcount != 1:
        raise BizError("task_full", "This task has no remaining slots.")
    cur = conn.execute(
        "INSERT INTO task_completions (task_id, user_id, submission_id, reward_nano, created_at) VALUES (?,?,?,?,?)",
        (task_id, int(user_id), submission_id, reward, now()))
    completion_id = cur.lastrowid
    apply_balance(conn, user_id, reward, "TASK_REWARD",
                  reference=f"task:{task_id}", meta=json.dumps({"title": task["title"]}))
    add_notification_conn(conn, user_id, "reward", "Task approved",
                          f'You earned {reward/NANO:g} BNB for “{task["title"]}”.')
    maybe_qualify_referral(conn, user_id)
    return completion_id, reward


# --------------------------------------------------------------------------- #
#  Proof submissions
# --------------------------------------------------------------------------- #

def submit_proof(task, user_id, mime, data_bytes, filename, comment):
    with tx() as conn:
        row = conn.execute("SELECT * FROM task_submissions WHERE task_id=? AND user_id=?",
                           (task["id"], int(user_id))).fetchone()
        done = conn.execute("SELECT 1 FROM task_completions WHERE task_id=? AND user_id=?",
                            (task["id"], int(user_id))).fetchone()
        if done:
            raise BizError("already_completed", "Task already completed.")
        ts = now()
        if row is None:
            cur = conn.execute(
                "INSERT INTO task_submissions (task_id, user_id, status, proof_mime, proof_data, proof_filename, comment, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (task["id"], int(user_id), "pending", mime, data_bytes, filename, comment or "", ts, ts))
            sub_id = cur.lastrowid
        elif row["status"] == "rejected":
            conn.execute(
                "UPDATE task_submissions SET status='pending', proof_mime=?, proof_data=?, proof_filename=?, comment=?, "
                "rejection_reason=NULL, reviewed_by=NULL, reviewed_at=NULL, updated_at=? WHERE id=?",
                (mime, data_bytes, filename, comment or "", ts, row["id"]))
            sub_id = row["id"]
        else:
            raise BizError("already_pending", "Your proof is already pending review.")
    return sub_id


def get_submission(sub_id):
    r = q("SELECT id, task_id, user_id, status, proof_mime, proof_filename, comment, rejection_reason, "
          "reviewed_by, reviewed_at, created_at FROM task_submissions WHERE id=?", (int(sub_id),), one=True)
    return d(r)


def get_submission_proof(sub_id):
    return d(q("SELECT proof_mime, proof_data, proof_filename FROM task_submissions WHERE id=?", (int(sub_id),), one=True))


def list_submissions(status=None, limit=60):
    base = ("SELECT s.id, s.task_id, s.user_id, s.status, s.comment, s.rejection_reason, s.created_at, "
            "t.title AS task_title, t.reward_nano, u.username, u.first_name "
            "FROM task_submissions s JOIN tasks t ON t.id=s.task_id JOIN users u ON u.telegram_id=s.user_id ")
    if status:
        return dl(q(base + "WHERE s.status=? ORDER BY s.id DESC LIMIT ?", (status, limit)))
    return dl(q(base + "ORDER BY s.id DESC LIMIT ?", (limit,)))


def decide_submission(sub_id, approve, admin_id, reason=None):
    with tx() as conn:
        row = conn.execute("SELECT * FROM task_submissions WHERE id=?", (int(sub_id),)).fetchone()
        if not row:
            raise BizError("not_found", "Submission not found.")
        if row["status"] != "pending":
            raise BizError("already_reviewed", "Submission already reviewed.")
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
        ts = now()
        if approve:
            conn.execute("UPDATE task_submissions SET status='approved', reviewed_by=?, reviewed_at=?, updated_at=? WHERE id=?",
                         (int(admin_id), ts, ts, int(sub_id)))
            completion_id, reward = complete_task(conn, dict(task), row["user_id"], submission_id=int(sub_id))
            audit_conn(conn, admin_id, "SUBMISSION_APPROVED", f"submission:{sub_id}", f"task {row['task_id']} user {row['user_id']}")
        else:
            if not reason:
                raise BizError("reason_required", "A rejection reason is required.")
            conn.execute("UPDATE task_submissions SET status='rejected', rejection_reason=?, reviewed_by=?, reviewed_at=?, updated_at=? WHERE id=?",
                         (reason, int(admin_id), ts, ts, int(sub_id)))
            reward = 0
            add_notification_conn(conn, row["user_id"], "task_rejected", "Task rejected",
                                  f'Your proof for “{task["title"]}” was rejected. Reason: {reason}')
            audit_conn(conn, admin_id, "SUBMISSION_REJECTED", f"submission:{sub_id}", reason)
    return {"approved": bool(approve), "reward_nano": reward}


# --------------------------------------------------------------------------- #
#  Referrals
# --------------------------------------------------------------------------- #

def handle_referral(referrer_id, referred_id, is_new_user):
    """Guarded: no self-referrals, no re-attribution of existing users, UNIQUE(referred_id)."""
    if not is_new_user:
        return False
    if int(referrer_id) == int(referred_id):
        return False
    if not get_user(referrer_id):
        return False
    with tx() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO referrals (referrer_id, referred_id, status, created_at) VALUES (?,?, 'pending', ?)",
            (int(referrer_id), int(referred_id), now()))
        if cur.rowcount == 1:
            conn.execute("UPDATE users SET referred_by=? WHERE telegram_id=?", (int(referrer_id), int(referred_id)))
            return True
    return False


def maybe_qualify_referral(conn, user_id):
    """Credit the referrer exactly once when the referred user qualifies."""
    row = conn.execute("SELECT * FROM referrals WHERE referred_id=? AND rewarded=0", (int(user_id),)).fetchone()
    if not row:
        return
    min_tasks = int(get_setting("referral_min_tasks", "1") or 1)
    done = conn.execute("SELECT COUNT(*) c FROM task_completions WHERE user_id=?", (int(user_id),)).fetchone()["c"]
    if done < min_tasks:
        return
    reward = int(get_setting("referral_reward_nano", DEFAULTS["referral_reward_nano"]))
    cur = conn.execute("UPDATE referrals SET status='qualified', rewarded=1, reward_nano=?, qualified_at=? WHERE id=? AND rewarded=0",
                       (reward, now(), row["id"]))
    if cur.rowcount != 1:
        return
    apply_balance(conn, row["referrer_id"], reward, "REFERRAL_REWARD",
                  reference=f"referral:{row['id']}", meta=json.dumps({"referred": int(user_id)}))
    add_notification_conn(conn, row["referrer_id"], "referral", "Referral reward",
                          f"You earned {reward/NANO:g} BNB — your referral qualified.")


def referral_stats(user_id):
    r = q("SELECT COUNT(*) total, SUM(CASE WHEN status='qualified' THEN 1 ELSE 0 END) qualified "
          "FROM referrals WHERE referrer_id=?", (int(user_id),), one=True)
    total = r["total"] or 0
    qual = r["qualified"] or 0
    u = get_user(user_id)
    return {"total": total, "qualified": qual, "pending": total - qual,
            "earnings_nano": (u or {}).get("referral_earnings_nano", 0)}


def list_referrals(user_id, limit=50):
    return dl(q(
        "SELECT r.*, u.username, u.first_name FROM referrals r LEFT JOIN users u ON u.telegram_id=r.referred_id "
        "WHERE r.referrer_id=? ORDER BY r.id DESC LIMIT ?", (int(user_id), limit)))


def admin_referral_overview(limit=60):
    top = dl(q(
        "SELECT r.referrer_id, u.username, u.first_name, COUNT(*) total, "
        "SUM(CASE WHEN r.status='qualified' THEN 1 ELSE 0 END) qualified, SUM(r.reward_nano) paid "
        "FROM referrals r LEFT JOIN users u ON u.telegram_id=r.referrer_id "
        "GROUP BY r.referrer_id ORDER BY total DESC LIMIT ?", (limit,)))
    return top


# --------------------------------------------------------------------------- #
#  Daily bonus
# --------------------------------------------------------------------------- #

def create_bonus_code(code, reward_nano, max_winners, expires_at, admin_id):
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO daily_bonus_codes (code, reward_nano, max_winners, expires_at, active, created_by, created_at) "
            "VALUES (?,?,?,?,1,?,?)",
            (code, int(reward_nano), int(max_winners or 0), expires_at or None, int(admin_id), now()))
        audit_conn(conn, admin_id, "BONUS_CREATED", f"code:{code}", f"{reward_nano} wei")
        return cur.lastrowid


def list_bonus_codes():
    return dl(q("SELECT id, code, reward_nano, max_winners, current_winners, expires_at, active, created_at "
                "FROM daily_bonus_codes ORDER BY id DESC"))


def toggle_bonus_code(code_id, active, admin_id):
    with tx() as conn:
        conn.execute("UPDATE daily_bonus_codes SET active=? WHERE id=?", (1 if active else 0, int(code_id)))
        audit_conn(conn, admin_id, "BONUS_TOGGLED", f"code_id:{code_id}", "active" if active else "inactive")


def expire_bonus_codes():
    with tx() as conn:
        cur = conn.execute("UPDATE daily_bonus_codes SET active=0 WHERE active=1 AND expires_at IS NOT NULL AND expires_at <= ?", (now(),))
        return cur.rowcount


def active_bonus_exists():
    r = q("SELECT COUNT(*) c FROM daily_bonus_codes WHERE active=1 AND (expires_at IS NULL OR expires_at > ?)", (now(),), one=True)
    return r["c"] > 0


def claim_bonus_code(user_id, code_text):
    code_text = (code_text or "").strip()
    with tx() as conn:
        row = conn.execute("SELECT * FROM daily_bonus_codes WHERE code=?", (code_text,)).fetchone()
        if not row:
            raise BizError("bad_code", "Invalid bonus code.")
        if not row["active"]:
            raise BizError("inactive", "This bonus code is no longer active.")
        if row["expires_at"] and row["expires_at"] <= now():
            raise BizError("expired", "This bonus code has expired.")
        if row["max_winners"] and row["current_winners"] >= row["max_winners"]:
            raise BizError("full", "This bonus code has reached its winner limit.")
        claimed = conn.execute("SELECT 1 FROM daily_bonus_claims WHERE code_id=? AND user_id=?",
                               (row["id"], int(user_id))).fetchone()
        if claimed:
            raise BizError("claimed", "You already claimed this code.")
        cur = conn.execute("UPDATE daily_bonus_codes SET current_winners=current_winners+1 WHERE id=?"
                           + (" AND current_winners < max_winners" if row["max_winners"] else ""), (row["id"],))
        if cur.rowcount != 1:
            raise BizError("full", "This bonus code has reached its winner limit.")
        conn.execute("INSERT INTO daily_bonus_claims (code_id, user_id, reward_nano, created_at) VALUES (?,?,?,?)",
                     (row["id"], int(user_id), row["reward_nano"], now()))
        apply_balance(conn, user_id, row["reward_nano"], "BONUS", reference=f"bonus:{row['id']}",
                      meta=json.dumps({"code": code_text}))
        add_notification_conn(conn, user_id, "bonus", "Daily bonus",
                              f"Bonus code {code_text} credited {row['reward_nano']/NANO:g} BNB to your balance.")
        return row["reward_nano"]


# --------------------------------------------------------------------------- #
#  Announcements
# --------------------------------------------------------------------------- #

def create_announcement(title, message, admin_id):
    with tx() as conn:
        cur = conn.execute("INSERT INTO announcements (title, message, active, created_by, created_at) VALUES (?,?,1,?,?)",
                           (title, message, int(admin_id), now()))
        audit_conn(conn, admin_id, "ANNOUNCEMENT_CREATED", f"announcement:{cur.lastrowid}", title)
        return cur.lastrowid


def list_announcements(active_only=False, limit=50):
    if active_only:
        return dl(q("SELECT * FROM announcements WHERE active=1 ORDER BY id DESC LIMIT ?", (limit,)))
    return dl(q("SELECT * FROM announcements ORDER BY id DESC LIMIT ?", (limit,)))


def toggle_announcement(aid, active, admin_id):
    with tx() as conn:
        conn.execute("UPDATE announcements SET active=? WHERE id=?", (1 if active else 0, int(aid)))
        audit_conn(conn, admin_id, "ANNOUNCEMENT_TOGGLED", f"announcement:{aid}", str(active))


def delete_announcement(aid, admin_id):
    with tx() as conn:
        conn.execute("DELETE FROM announcements WHERE id=?", (int(aid),))
        audit_conn(conn, admin_id, "ANNOUNCEMENT_DELETED", f"announcement:{aid}", "")


# --------------------------------------------------------------------------- #
#  Withdrawals (atomic reservation via WITHDRAWAL_HOLD)
# --------------------------------------------------------------------------- #

def _receipt_id():
    return "UT-" + datetime.now(timezone.utc).strftime("%Y%m%d") + "-" + secrets.token_hex(3).upper()


def active_withdrawal(user_id):
    return d(q("SELECT * FROM withdrawals WHERE user_id=? AND status IN ('pending','processing') "
               "ORDER BY id DESC LIMIT 1", (int(user_id),), one=True))


def create_withdrawal(user_id, amount_nano, fee_nano, wallet):
    amount_nano, fee_nano = int(amount_nano), int(fee_nano)
    if amount_nano <= 0:
        raise BizError("bad_amount", "Invalid amount.")
    with tx() as conn:
        if conn.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status IN ('pending','processing')",
                        (int(user_id),)).fetchone():
            raise BizError("active_exists", "You already have a withdrawal in progress.")
        net = amount_nano - fee_nano
        if net <= 0:
            raise BizError("bad_amount", "Amount does not cover the fee.")
        rid = _receipt_id()
        cur = conn.execute(
            "INSERT INTO withdrawals (user_id, amount_nano, fee_nano, net_nano, wallet_address, status, receipt_id, created_at) "
            "VALUES (?,?,?,?,?,'pending',?,?)",
            (int(user_id), amount_nano, fee_nano, net, wallet, rid, now()))
        wid = cur.lastrowid
        apply_balance(conn, user_id, -amount_nano, "WITHDRAWAL_HOLD",
                      reference=f"wd:{wid}", meta=json.dumps({"receipt": rid}))
        add_notification_conn(conn, user_id, "withdrawal", "Withdrawal created",
                              f"Your withdrawal of {amount_nano/NANO:g} BNB was created and funds are reserved.")
    return d(q("SELECT * FROM withdrawals WHERE id=?", (wid,), one=True))


def set_withdrawal_processing(wid, admin_id):
    with tx() as conn:
        cur = conn.execute("UPDATE withdrawals SET status='processing', processed_by=? WHERE id=? AND status='pending'",
                           (int(admin_id), int(wid)))
        if cur.rowcount != 1:
            raise BizError("bad_state", "Withdrawal is not pending.")
        row = conn.execute("SELECT * FROM withdrawals WHERE id=?", (int(wid),)).fetchone()
        add_notification_conn(conn, row["user_id"], "withdrawal", "Withdrawal processing",
                              f"Your withdrawal {row['receipt_id']} is now being processed.")
        audit_conn(conn, admin_id, "WITHDRAWAL_PROCESSED", f"wd:{wid}", "")
    return True


def reject_withdrawal(wid, admin_id, reason):
    with tx() as conn:
        row = conn.execute("SELECT * FROM withdrawals WHERE id=?", (int(wid),)).fetchone()
        if not row:
            raise BizError("not_found", "Withdrawal not found.")
        if row["status"] not in ("pending", "processing"):
            raise BizError("bad_state", "Only pending/processing withdrawals can be rejected.")
        cur = conn.execute(
            "UPDATE withdrawals SET status='rejected', reject_reason=?, processed_by=?, processed_at=? "
            "WHERE id=? AND status IN ('pending','processing')",
            (reason or "Rejected by administrator", int(admin_id), now(), int(wid)))
        if cur.rowcount != 1:
            raise BizError("bad_state", "Withdrawal state changed concurrently.")
        apply_balance(conn, row["user_id"], int(row["amount_nano"]), "WITHDRAWAL_REJECTED",
                      reference=f"wd:{wid}", meta=json.dumps({"receipt": row["receipt_id"], "reason": reason}))
        add_notification_conn(conn, row["user_id"], "withdrawal", "Withdrawal rejected",
                              f"Your withdrawal {row['receipt_id']} was rejected and funds returned. Reason: {reason}")
        audit_conn(conn, admin_id, "WITHDRAWAL_REJECTED", f"wd:{wid}", reason or "")
    return True


def mark_withdrawal_paid(wid, admin_id, tx_hash=None, manual=True):
    """Only a REAL payment may reach this. Refuses to invent hashes — tx_hash stays NULL if none."""
    with tx() as conn:
        row = conn.execute("SELECT * FROM withdrawals WHERE id=?", (int(wid),)).fetchone()
        if not row:
            raise BizError("not_found", "Withdrawal not found.")
        if row["status"] not in ("pending", "processing"):
            raise BizError("bad_state", "Withdrawal already finalized.")
        cur = conn.execute(
            "UPDATE withdrawals SET status='paid', tx_hash=?, manual=?, processed_by=?, processed_at=? "
            "WHERE id=? AND status IN ('pending','processing')",
            (tx_hash or None, 1 if manual else 0, int(admin_id), now(), int(wid)))
        if cur.rowcount != 1:
            raise BizError("bad_state", "Withdrawal state changed concurrently.")
        conn.execute("UPDATE users SET total_withdrawn_nano=total_withdrawn_nano+? WHERE telegram_id=?",
                     (int(row["amount_nano"]), row["user_id"]))
        bal = conn.execute("SELECT balance_nano FROM users WHERE telegram_id=?", (row["user_id"],)).fetchone()["balance_nano"]
        conn.execute(
            "INSERT INTO transactions (user_id, type, amount_nano, balance_before_nano, balance_after_nano, reference, meta, created_at) "
            "VALUES (?,?,0,?,?,?,?,?)",
            (row["user_id"], "WITHDRAWAL_PAID", bal, bal, f"wd:{wid}",
             json.dumps({"receipt": row["receipt_id"], "net_nano": row["net_nano"],
                         "tx_hash": tx_hash, "manual": bool(manual)}), now()))
        add_notification_conn(conn, row["user_id"], "withdrawal", "Withdrawal paid",
                              f"Your withdrawal {row['receipt_id']} of {row['net_nano']/NANO:g} BNB has been paid.")
        audit_conn(conn, admin_id, "WITHDRAWAL_PAID", f"wd:{wid}", tx_hash or "manual payment")
    return d(q("SELECT * FROM withdrawals WHERE id=?", (int(wid),), one=True))


def list_withdrawals(status=None, limit=60):
    base = ("SELECT w.*, u.username, u.first_name FROM withdrawals w JOIN users u ON u.telegram_id=w.user_id ")
    if status:
        return dl(q(base + "WHERE w.status=? ORDER BY w.id DESC LIMIT ?", (status, limit)))
    return dl(q(base + "ORDER BY w.id DESC LIMIT ?", (limit,)))


def user_withdrawals(user_id, limit=30):
    return dl(q("SELECT * FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT ?", (int(user_id), limit)))


def get_withdrawal(wid):
    return d(q("SELECT w.*, u.username, u.first_name FROM withdrawals w "
               "JOIN users u ON u.telegram_id=w.user_id WHERE w.id=?", (int(wid),), one=True))


def attach_withdrawal_proof(wid, mime, data_bytes, filename, admin_id):
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO withdrawal_proofs (withdrawal_id, filename, mime, data, uploaded_by, created_at) VALUES (?,?,?,?,?,?)",
            (int(wid), filename, mime, data_bytes, int(admin_id), now()))
        return cur.lastrowid


def latest_withdrawal_proof(wid):
    return d(q("SELECT id, filename, mime, created_at FROM withdrawal_proofs WHERE withdrawal_id=? ORDER BY id DESC LIMIT 1",
               (int(wid),), one=True))


def get_withdrawal_proof(proof_id):
    return d(q("SELECT * FROM withdrawal_proofs WHERE id=?", (int(proof_id),), one=True))


# --------------------------------------------------------------------------- #
#  Membership monitoring
# --------------------------------------------------------------------------- #

def queue_membership_monitor(user_id, chat_ref, task_id, completion_id, reward_nano, delay_hours):
    after = (datetime.now(timezone.utc) + timedelta(hours=float(delay_hours))).isoformat(timespec="seconds")
    with tx() as conn:
        conn.execute(
            "INSERT INTO telegram_memberships (user_id, chat_ref, task_id, completion_id, reward_nano, monitor_after, status, created_at) "
            "VALUES (?,?,?,?,?,?, 'monitoring', ?)",
            (int(user_id), chat_ref, int(task_id), int(completion_id), int(reward_nano), after, now()))


def due_monitors(limit=50):
    return dl(q("SELECT * FROM telegram_memberships WHERE status='monitoring' AND monitor_after <= ? ORDER BY id LIMIT ?",
                (now(), limit)))


def mark_monitor_passed(monitor_id):
    with tx() as conn:
        conn.execute("UPDATE telegram_memberships SET status='passed', checked_at=? WHERE id=? AND status='monitoring'",
                     (now(), int(monitor_id)))


def mark_monitor_left(monitor_id):
    """Reverse ONLY the original reward, never more, never below zero, never twice."""
    with tx() as conn:
        m = conn.execute("SELECT * FROM telegram_memberships WHERE id=?", (int(monitor_id),)).fetchone()
        if not m or m["status"] != "monitoring":
            return None
        cur = conn.execute("UPDATE telegram_memberships SET status='left', checked_at=?, reversed=1 WHERE id=? AND status='monitoring'",
                           (now(), int(monitor_id)))
        if cur.rowcount != 1:
            return None
        reward = int(m["reward_nano"])
        bal = conn.execute("SELECT balance_nano FROM users WHERE telegram_id=?", (m["user_id"],)).fetchone()
        balance = int(bal["balance_nano"]) if bal else 0
        portion = max(0, min(balance, reward))
        outstanding = reward - portion
        if portion > 0:
            apply_balance(conn, m["user_id"], -portion, "MEMBERSHIP_REVERSAL",
                          reference=f"membership:{monitor_id}",
                          meta=json.dumps({"original_reward": reward, "outstanding": outstanding}))
        conn.execute(
            "INSERT INTO membership_violations (user_id, membership_id, task_id, completion_id, reward_nano, reversed_nano, outstanding_nano, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (m["user_id"], int(monitor_id), m["task_id"], m["completion_id"], reward, portion, outstanding, now()))
        add_notification_conn(conn, m["user_id"], "violation", "Membership violation",
                              f"You left {m['chat_ref']} after being rewarded. {portion/NANO:g} BNB was reversed."
                              + (f" {outstanding/NANO:g} BNB remains outstanding." if outstanding else ""))
        return {"user_id": m["user_id"], "reward_nano": reward, "reversed_nano": portion,
                "outstanding_nano": outstanding, "chat_ref": m["chat_ref"]}


def list_monitors(limit=80):
    return dl(q("SELECT m.*, u.username FROM telegram_memberships m LEFT JOIN users u ON u.telegram_id=m.user_id "
                "ORDER BY m.id DESC LIMIT ?", (limit,)))


def list_violations(limit=80):
    return dl(q("SELECT v.*, u.username FROM membership_violations v LEFT JOIN users u ON u.telegram_id=v.user_id "
                "ORDER BY v.id DESC LIMIT ?", (limit,)))


# --------------------------------------------------------------------------- #
#  Notifications
# --------------------------------------------------------------------------- #

def add_notification_conn(conn, user_id, ntype, title, message):
    conn.execute(
        "INSERT INTO notifications (user_id, type, title, message, read, telegram_sent, created_at) VALUES (?,?,?,?,0,0,?)",
        (int(user_id), ntype, title, message, now()))


def add_notification(user_id, ntype, title, message):
    with tx() as conn:
        add_notification_conn(conn, user_id, ntype, title, message)


def list_notifications(user_id, limit=60):
    return dl(q("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT ?", (int(user_id), limit)))


def unread_notification_count(user_id):
    r = q("SELECT COUNT(*) c FROM notifications WHERE user_id=? AND read=0", (int(user_id),), one=True)
    return r["c"]


def mark_notifications_read(user_id):
    with tx() as conn:
        conn.execute("UPDATE notifications SET read=1 WHERE user_id=?", (int(user_id),))


def unsent_telegram_notifications(limit=15):
    return dl(q("SELECT * FROM notifications WHERE telegram_sent=0 ORDER BY id LIMIT ?", (limit,)))


def mark_telegram_sent(ids):
    if not ids:
        return
    with tx() as conn:
        conn.execute(f"UPDATE notifications SET telegram_sent=1 WHERE id IN ({','.join('?'*len(ids))})", tuple(ids))


def broadcast_notification(ntype, title, message):
    with tx() as conn:
        ids = [r["telegram_id"] for r in conn.execute("SELECT telegram_id FROM users WHERE status != 'banned'").fetchall()]
        for uid in ids:
            add_notification_conn(conn, uid, ntype, title, message)
    return len(ids)


# --------------------------------------------------------------------------- #
#  Support chat
# --------------------------------------------------------------------------- #

def get_or_create_conversation(user_id):
    row = q("SELECT * FROM support_conversations WHERE user_id=?", (int(user_id),), one=True)
    if row:
        return d(row)
    with tx() as conn:
        cur = conn.execute(
            "INSERT INTO support_conversations (user_id, status, created_at, updated_at) VALUES (?, 'open', ?, ?)",
            (int(user_id), now(), now()))
        return d(conn.execute("SELECT * FROM support_conversations WHERE id=?", (cur.lastrowid,)).fetchone())


def list_conv_messages(conv_id, limit=200):
    return dl(q("SELECT * FROM support_messages WHERE conversation_id=? ORDER BY id LIMIT ?", (int(conv_id), limit)))


def add_support_message(conv_id, sender_id, role, message):
    message = (message or "").strip()
    if not message:
        raise BizError("empty", "Message cannot be empty.")
    if len(message) > 1500:
        raise BizError("too_long", "Message too long (max 1500 chars).")
    with tx() as conn:
        conv = conn.execute("SELECT * FROM support_conversations WHERE id=?", (int(conv_id),)).fetchone()
        if not conv:
            raise BizError("not_found", "Conversation not found.")
        if role == "user" and conv["status"] != "open":
            raise BizError("closed", "This conversation is closed. Wait for support to reopen it.")
        cur = conn.execute(
            "INSERT INTO support_messages (conversation_id, sender_id, sender_role, message, created_at) VALUES (?,?,?,?,?)",
            (int(conv_id), int(sender_id), role, message, now()))
        if role == "user":
            conn.execute("UPDATE support_conversations SET admin_unread=admin_unread+1, updated_at=? WHERE id=?",
                         (now(), int(conv_id)))
        else:
            conn.execute("UPDATE support_conversations SET user_unread=user_unread+1, updated_at=? WHERE id=?",
                         (now(), int(conv_id)))
            add_notification_conn(conn, conv["user_id"], "support", "Support replied", message[:140])
        msg = conn.execute("SELECT * FROM support_messages WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(msg)


def support_mark_read(conv_id, side):
    with tx() as conn:
        if side == "admin":
            conn.execute("UPDATE support_conversations SET admin_unread=0 WHERE id=?", (int(conv_id),))
        else:
            conn.execute("UPDATE support_conversations SET user_unread=0 WHERE id=?", (int(conv_id),))


def support_set_status(conv_id, status, admin_id):
    with tx() as conn:
        conn.execute("UPDATE support_conversations SET status=?, updated_at=? WHERE id=?",
                     (status, now(), int(conv_id)))
        audit_conn(conn, admin_id, "SUPPORT_" + status.upper(), f"conv:{conv_id}", "")


def list_conversations(limit=60):
    return dl(q(
        "SELECT c.*, u.username, u.first_name, "
        "(SELECT message FROM support_messages sm WHERE sm.conversation_id=c.id "
        " ORDER BY sm.id DESC LIMIT 1) AS last_message "
        "FROM support_conversations c JOIN users u ON u.telegram_id=c.user_id "
        "ORDER BY c.updated_at DESC LIMIT ?", (limit,)))


def get_conversation(conv_id):
    return d(q("SELECT c.*, u.username, u.first_name FROM support_conversations c "
               "JOIN users u ON u.telegram_id=c.user_id WHERE c.id=?", (int(conv_id),), one=True))


# --------------------------------------------------------------------------- #
#  Audit
# --------------------------------------------------------------------------- #

def audit_conn(conn, admin_id, action, target=None, details=None):
    conn.execute("INSERT INTO admin_audit_logs (admin_id, action, target, details, created_at) VALUES (?,?,?,?,?)",
                 (int(admin_id), action, target, details, now()))


def audit(admin_id, action, target=None, details=None):
    with tx() as conn:
        audit_conn(conn, admin_id, action, target, details)


def list_audit(limit=100):
    return dl(q("SELECT a.*, u.username AS admin_username FROM admin_audit_logs a "
                "LEFT JOIN users u ON u.telegram_id=a.admin_id ORDER BY a.id DESC LIMIT ?", (limit,)))


# --------------------------------------------------------------------------- #
#  Admin overview stats (all REAL database numbers)
# --------------------------------------------------------------------------- #

def overview_stats():
    def one(sql, p=()):
        return q(sql, p, one=True)
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    return {
        "users_total": one("SELECT COUNT(*) c FROM users")["c"],
        "users_active_24h": one("SELECT COUNT(*) c FROM users WHERE last_seen_at >= ?", (day_ago,))["c"],
        "users_banned": one("SELECT COUNT(*) c FROM users WHERE status='banned'")["c"],
        "tasks_total": one("SELECT COUNT(*) c FROM tasks")["c"],
        "tasks_active": one("SELECT COUNT(*) c FROM tasks WHERE active=1")["c"],
        "completions_total": one("SELECT COUNT(*) c FROM task_completions")["c"],
        "submissions_pending": one("SELECT COUNT(*) c FROM task_submissions WHERE status='pending'")["c"],
        "submissions_approved": one("SELECT COUNT(*) c FROM task_submissions WHERE status='approved'")["c"],
        "submissions_rejected": one("SELECT COUNT(*) c FROM task_submissions WHERE status='rejected'")["c"],
        "rewards_paid_nano": one("SELECT COALESCE(SUM(amount_nano),0) s FROM transactions WHERE type IN ('TASK_REWARD','REFERRAL_REWARD','BONUS')")["s"],
        "withdrawals_pending": one("SELECT COUNT(*) c FROM withdrawals WHERE status='pending'")["c"],
        "withdrawals_processing": one("SELECT COUNT(*) c FROM withdrawals WHERE status='processing'")["c"],
        "withdrawals_paid": one("SELECT COUNT(*) c FROM withdrawals WHERE status='paid'")["c"],
        "withdrawals_paid_nano": one("SELECT COALESCE(SUM(amount_nano),0) s FROM withdrawals WHERE status='paid'")["s"],
        "referrals_total": one("SELECT COUNT(*) c FROM referrals")["c"],
        "referrals_qualified": one("SELECT COUNT(*) c FROM referrals WHERE status='qualified'")["c"],
        "memberships_monitoring": one("SELECT COUNT(*) c FROM telegram_memberships WHERE status='monitoring'")["c"],
        "violations_total": one("SELECT COUNT(*) c FROM membership_violations")["c"],
        "support_open": one("SELECT COUNT(*) c FROM support_conversations WHERE status='open'")["c"],
        "support_admin_unread": one("SELECT COALESCE(SUM(admin_unread),0) s FROM support_conversations")["s"],
    }
