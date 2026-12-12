"""Thread-safe SQLite persistence for accounts, knowledge, history, orders and metering."""

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .errors import APIError
from .plans import PLANS, TRIAL_MINUTES
from .security import hash_password, new_session_token, token_digest, verify_password

MAX_USAGE_GAP = 120

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    plan_id TEXT NOT NULL DEFAULT 'trial',
    plan_expires_at REAL,
    seconds_balance INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    char_count INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge_chunks (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    embedding_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunks_user ON knowledge_chunks(user_id);
CREATE TABLE IF NOT EXISTS practice_sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    mode TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user_updated ON practice_sessions(user_id, updated_at DESC);
CREATE TABLE IF NOT EXISTS history_entries (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES practice_sessions(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    candidate_answer TEXT NOT NULL DEFAULT '',
    sources_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_session ON history_entries(session_id, created_at);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_order_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    started_at REAL NOT NULL,
    last_billed_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    billed_seconds INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_usage_user_active ON usage_sessions(user_id, active);
"""


def iso_time(timestamp):
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


class Database:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._write_lock = threading.RLock()
        with self.connect() as connection:
            connection.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=15000")
        try:
            yield connection
        finally:
            connection.close()

    def _user_row(self, connection, user_id):
        row = connection.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise APIError(401, "登录状态已失效，请重新登录。", "auth_required")
        return row

    def public_user(self, user_id):
        with self.connect() as connection:
            row = self._user_row(connection, user_id)
            return self._public_row(row)

    def _public_row(self, row):
        expired = bool(row["plan_expires_at"] and row["plan_expires_at"] <= self.clock())
        available = 0 if expired else max(0, row["seconds_balance"])
        return {
            "id": row["id"], "email": row["email"], "displayName": row["display_name"],
            "planId": row["plan_id"], "planName": PLANS.get(row["plan_id"], {}).get("name", "免费体验"),
            "planExpiresAt": iso_time(row["plan_expires_at"]),
            "secondsBalance": available, "minutesBalance": round(available / 60, 1),
            "createdAt": iso_time(row["created_at"]),
        }

    def register(self, email, display_name, password):
        salt, password_hash = hash_password(password)
        now = self.clock()
        try:
            with self._write_lock, self.connect() as connection:
                cursor = connection.execute(
                    "INSERT INTO users(email,display_name,password_salt,password_hash,plan_id,seconds_balance,created_at) "
                    "VALUES(?,?,?,?, 'trial',?,?)",
                    (email, display_name, salt, password_hash, TRIAL_MINUTES * 60, now),
                )
                user_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            raise APIError(409, "该邮箱已注册，请直接登录。", "email_exists") from None
        return self.public_user(user_id)

    def authenticate(self, email, password):
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM users WHERE email=? COLLATE NOCASE", (email,)).fetchone()
            # Keep a password-hash operation on the not-found path as well.
            if not row:
                hash_password(password, bytes.fromhex("00112233445566778899aabbccddeeff"))
                raise APIError(401, "邮箱或密码不正确。", "invalid_credentials")
            if not verify_password(password, row["password_salt"], row["password_hash"]):
                raise APIError(401, "邮箱或密码不正确。", "invalid_credentials")
            return self._public_row(row)

    def create_auth_session(self, user_id):
        token = new_session_token()
        now = self.clock()
        with self._write_lock, self.connect() as connection:
            connection.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (now,))
            connection.execute(
                "INSERT INTO auth_sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
                (token_digest(token), user_id, now, now + 30 * 86400),
            )
        return token

    def user_for_token(self, token):
        if not token:
            return None
        try:
            digest = token_digest(token)
        except (UnicodeError, AttributeError):
            return None
        with self.connect() as connection:
            row = connection.execute(
                "SELECT user_id FROM auth_sessions WHERE token_hash=? AND expires_at>?",
                (digest, self.clock()),
            ).fetchone()
            return row["user_id"] if row else None

    def delete_auth_session(self, token):
        if not token:
            return
        with self._write_lock, self.connect() as connection:
            connection.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_digest(token),))

    def require_active_usage(self, user_id, usage_id):
        if not isinstance(usage_id, str) or not usage_id:
            raise APIError(402, "请先开始一次计时会话。", "usage_required")
        with self._write_lock, self.connect() as connection:
            row = connection.execute(
                "SELECT last_billed_at FROM usage_sessions WHERE id=? AND user_id=? AND active=1",
                (usage_id, user_id),
            ).fetchone()
            if not row:
                raise APIError(402, "计时会话已结束，请重新开始。", "usage_required")
            # 两次心跳之间也可能用尽时长，先结清再返回提示。
            remaining = self._public_row(self._user_row(connection, user_id))["secondsBalance"]
            elapsed = max(0, int(self.clock() - row["last_billed_at"]))
            if elapsed > MAX_USAGE_GAP:
                self.settle_usage(user_id, usage_id, close=True)
                raise APIError(402, "计时已中断，请重新开始。", "usage_required")
            if remaining <= elapsed:
                self.settle_usage(user_id, usage_id, close=True)
                raise APIError(402, "可用时长已用完，仍可使用本地演示。", "insufficient_minutes")

    def start_usage(self, user_id, kind):
        if kind not in ("interview", "written", "practice"):
            raise APIError(400, "计时类型不受支持。", "invalid_usage_kind")
        now = self.clock()
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                user = self._public_row(self._user_row(connection, user_id))
                if user["secondsBalance"] <= 0:
                    raise APIError(402, "可用时长已用完，仍可使用本地演示。", "insufficient_minutes")
                usage_id = uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO usage_sessions(id,user_id,kind,started_at,last_billed_at,last_seen_at) VALUES(?,?,?,?,?,?)",
                    (usage_id, user_id, kind, now, now, now),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return {"usageId": usage_id, "kind": kind, "user": self.public_user(user_id)}

    def settle_usage(self, user_id, usage_id, close=False):
        now = self.clock()
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM usage_sessions WHERE id=? AND user_id=?", (usage_id, user_id)
                ).fetchone()
                if not row:
                    raise APIError(404, "计时会话不存在。", "usage_not_found")
                active = bool(row["active"] and not close)
                if row["active"]:
                    # 正常心跳间隔为 20 秒。长时间中断后按既有上限结算，结束旧会话。
                    gap = max(0, int(now - row["last_billed_at"]))
                    elapsed = min(MAX_USAGE_GAP, gap)
                    user = self._user_row(connection, user_id)
                    expired = bool(user["plan_expires_at"] and user["plan_expires_at"] <= now)
                    consumed = 0 if expired else min(elapsed, max(0, user["seconds_balance"]))
                    connection.execute("UPDATE users SET seconds_balance=MAX(0,seconds_balance-?) WHERE id=?", (consumed, user_id))
                    active = (not close and not expired and gap <= MAX_USAGE_GAP
                              and user["seconds_balance"] > consumed)
                    connection.execute(
                        "UPDATE usage_sessions SET last_billed_at=?,last_seen_at=?,billed_seconds=billed_seconds+?,active=? WHERE id=?",
                        (now, now, consumed, 1 if active else 0, usage_id),
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return {"usageId": usage_id, "active": active, "user": self.public_user(user_id)}

    def create_session(self, user_id, mode, title="新会话"):
        if mode not in ("interview", "written", "practice"):
            raise APIError(400, "会话类型不受支持。")
        now = self.clock()
        session_id = uuid.uuid4().hex
        with self._write_lock, self.connect() as connection:
            connection.execute(
                "INSERT INTO practice_sessions(id,user_id,title,mode,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (session_id, user_id, title[:120] or "新会话", mode, now, now),
            )
        return {"id": session_id, "title": title[:120] or "新会话", "mode": mode,
                "createdAt": iso_time(now), "updatedAt": iso_time(now)}

    def add_entry(self, user_id, session_id, mode, question, answer, candidate_answer="", sources=None):
        if not question.strip() or not answer.strip():
            raise APIError(400, "题目和回答不能为空。")
        now = self.clock()
        entry_id = uuid.uuid4().hex
        sources_json = json.dumps(sources or [], ensure_ascii=False)
        with self._write_lock, self.connect() as connection:
            owned = connection.execute(
                "SELECT title FROM practice_sessions WHERE id=? AND user_id=?", (session_id, user_id)
            ).fetchone()
            if not owned:
                raise APIError(404, "会话不存在。", "session_not_found")
            connection.execute(
                "INSERT INTO history_entries(id,session_id,user_id,mode,question,answer,candidate_answer,sources_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (entry_id, session_id, user_id, mode, question[:20000], answer[:100000],
                 candidate_answer[:20000], sources_json, now),
            )
            title = owned["title"]
            if title == "新会话":
                title = question.replace("\n", " ")[:60]
            connection.execute(
                "UPDATE practice_sessions SET title=?,updated_at=? WHERE id=?", (title, now, session_id)
            )
        return {"id": entry_id, "createdAt": iso_time(now)}

    def list_sessions(self, user_id, query=""):
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT s.*,(SELECT COUNT(*) FROM history_entries e WHERE e.session_id=s.id) AS entry_count "
                "FROM practice_sessions s WHERE s.user_id=? AND (?='' OR s.title LIKE ?) "
                "ORDER BY s.updated_at DESC LIMIT 200",
                (user_id, query, f"%{query}%"),
            ).fetchall()
        return [{"id": row["id"], "title": row["title"], "mode": row["mode"], "entryCount": row["entry_count"],
                 "createdAt": iso_time(row["created_at"]), "updatedAt": iso_time(row["updated_at"])}
                for row in rows]

    def session_entries(self, user_id, session_id):
        with self.connect() as connection:
            session = connection.execute(
                "SELECT * FROM practice_sessions WHERE id=? AND user_id=?", (session_id, user_id)
            ).fetchone()
            if not session:
                raise APIError(404, "会话不存在。", "session_not_found")
            rows = connection.execute(
                "SELECT * FROM history_entries WHERE session_id=? AND user_id=? ORDER BY created_at",
                (session_id, user_id),
            ).fetchall()
        entries = [{"id": row["id"], "mode": row["mode"], "question": row["question"],
                    "answer": row["answer"], "candidateAnswer": row["candidate_answer"],
                    "sources": json.loads(row["sources_json"]), "createdAt": iso_time(row["created_at"])}
                   for row in rows]
        return {"session": {"id": session["id"], "title": session["title"], "mode": session["mode"],
                            "createdAt": iso_time(session["created_at"]), "updatedAt": iso_time(session["updated_at"])},
                "entries": entries}

    def delete_session(self, user_id, session_id):
        with self._write_lock, self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM practice_sessions WHERE id=? AND user_id=?", (session_id, user_id)
            )
            if not cursor.rowcount:
                raise APIError(404, "会话不存在。", "session_not_found")

    def add_document(self, user_id, name, media_type, byte_size, text, chunks):
        document_id = uuid.uuid4().hex
        now = self.clock()
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO documents(id,user_id,name,media_type,byte_size,char_count,created_at) VALUES(?,?,?,?,?,?,?)",
                    (document_id, user_id, name, media_type, byte_size, len(text), now),
                )
                for ordinal, chunk in enumerate(chunks):
                    embedding = chunk.get("embedding")
                    connection.execute(
                        "INSERT INTO knowledge_chunks(id,document_id,user_id,ordinal,text,embedding_json) VALUES(?,?,?,?,?,?)",
                        (uuid.uuid4().hex, document_id, user_id, ordinal, chunk["text"],
                         json.dumps(embedding) if embedding else None),
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return {"id": document_id, "name": name, "mediaType": media_type, "byteSize": byte_size,
                "charCount": len(text), "chunkCount": len(chunks), "createdAt": iso_time(now)}

    def list_documents(self, user_id):
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT d.*,(SELECT COUNT(*) FROM knowledge_chunks c WHERE c.document_id=d.id) AS chunk_count "
                "FROM documents d WHERE user_id=? ORDER BY created_at DESC", (user_id,)
            ).fetchall()
        return [{"id": row["id"], "name": row["name"], "mediaType": row["media_type"],
                 "byteSize": row["byte_size"], "charCount": row["char_count"],
                 "chunkCount": row["chunk_count"], "createdAt": iso_time(row["created_at"])}
                for row in rows]

    def delete_document(self, user_id, document_id):
        with self._write_lock, self.connect() as connection:
            cursor = connection.execute("DELETE FROM documents WHERE id=? AND user_id=?", (document_id, user_id))
            if not cursor.rowcount:
                raise APIError(404, "资料不存在。", "document_not_found")

    def chunks_for_user(self, user_id):
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT c.*,d.name AS document_name FROM knowledge_chunks c "
                "JOIN documents d ON d.id=c.document_id WHERE c.user_id=?", (user_id,)
            ).fetchall()
        return [{"id": row["id"], "documentId": row["document_id"], "documentName": row["document_name"],
                 "ordinal": row["ordinal"], "text": row["text"],
                 "embedding": json.loads(row["embedding_json"]) if row["embedding_json"] else None}
                for row in rows]

    def create_order(self, user_id, plan_id):
        plan = PLANS.get(plan_id)
        if not plan:
            raise APIError(404, "套餐不存在。", "plan_not_found")
        now = self.clock()
        order_id = "OP" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:8].upper()
        with self._write_lock, self.connect() as connection:
            connection.execute(
                "INSERT INTO orders(id,user_id,plan_id,amount_cents,status,provider,created_at,updated_at) "
                "VALUES(?,?,?,?, 'pending','disabled',?,?)",
                (order_id, user_id, plan_id, plan["price_cents"], now, now),
            )
        return self.order(user_id, order_id)

    def order(self, user_id, order_id):
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user_id)).fetchone()
        if not row:
            raise APIError(404, "订单不存在。", "order_not_found")
        return {"id": row["id"], "planId": row["plan_id"], "amountCents": row["amount_cents"],
                "status": row["status"], "provider": row["provider"],
                "createdAt": iso_time(row["created_at"]), "updatedAt": iso_time(row["updated_at"])}

    def list_orders(self, user_id):
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT id FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (user_id,)
            ).fetchall()
        return [self.order(user_id, row["id"]) for row in rows]

    def mark_order_paid(self, user_id, order_id, provider, provider_order_id):
        """Internal settlement primitive for a future verified payment webhook.

        It is intentionally not exposed as an HTTP route. The caller must verify the
        provider signature and amount before invoking it.
        """
        now = self.clock()
        with self._write_lock, self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                order = connection.execute(
                    "SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user_id)
                ).fetchone()
                if not order:
                    raise APIError(404, "订单不存在。", "order_not_found")
                if order["status"] == "paid":
                    connection.execute("COMMIT")
                    return self.order(user_id, order_id)
                if order["status"] != "pending":
                    raise APIError(409, "当前订单状态不能入账。", "invalid_order_state")
                plan = PLANS[order["plan_id"]]
                if order["amount_cents"] != plan["price_cents"]:
                    raise APIError(409, "订单金额与套餐目录不一致。", "amount_mismatch")
                connection.execute(
                    "UPDATE orders SET status='paid',provider=?,provider_order_id=?,updated_at=? WHERE id=?",
                    (provider, provider_order_id, now, order_id),
                )
                connection.execute(
                    "UPDATE users SET plan_id=?,plan_expires_at=?,seconds_balance=seconds_balance+? WHERE id=?",
                    (plan["id"], now + plan["valid_days"] * 86400, plan["minutes"] * 60, user_id),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return self.order(user_id, order_id)
