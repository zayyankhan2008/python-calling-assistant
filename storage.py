import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid
from pathlib import Path


class RequestConflict(ValueError):
    pass


class Store:
    def __init__(self, path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS calls (
                id TEXT PRIMARY KEY, kind TEXT, request_key TEXT, details TEXT,
                stream_key TEXT UNIQUE, created REAL, expires REAL, state TEXT,
                sid TEXT, reply TEXT, UNIQUE(kind, request_key)
            );
            CREATE TABLE IF NOT EXISTS attempts (
                sid TEXT PRIMARY KEY, caller TEXT, at REAL, accepted INTEGER, opened INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS attempts_caller ON attempts(caller, at);
            CREATE TABLE IF NOT EXISTS messages (
                sid TEXT PRIMARY KEY, caller TEXT, name TEXT, message TEXT, at REAL
            );
            CREATE TABLE IF NOT EXISTS callbacks (
                id TEXT PRIMARY KEY, conversation_id TEXT UNIQUE, name TEXT NOT NULL,
                phone TEXT NOT NULL, reason TEXT NOT NULL, state TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id TEXT, event_type TEXT, agent_id TEXT, summary TEXT,
                status TEXT, at REAL, PRIMARY KEY(conversation_id, event_type)
            );
        """)

    def queue(self, kind, key, details):
        call_id, now = str(uuid.uuid4()), time.time()
        with self.db:
            new = self.db.execute("""
                INSERT INTO calls (id, kind, request_key, details, stream_key, created, expires, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'dialing') ON CONFLICT(kind, request_key) DO NOTHING
            """, (call_id, kind, key, json.dumps(details), secrets.token_hex(24), now, now+300)).rowcount
            row = self.db.execute("SELECT * FROM calls WHERE kind=? AND request_key=?", (kind, key)).fetchone()
            if kind != "reminder" and json.loads(row["details"]) != details:
                raise RequestConflict("This request key was already used with different details")
        return row, bool(new)

    def get(self, call_id):
        return self.db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()

    def attach_sid(self, call_id, sid):
        with self.db:
            self.db.execute("""UPDATE calls SET sid=?, state=CASE WHEN state='dialing'
                THEN 'ringing' ELSE state END WHERE id=? AND (sid IS NULL OR sid=?)""", (sid, call_id, sid))

    def open_call(self, key, sid):
        with self.db:
            return self.db.execute("""UPDATE calls SET sid=?, state='connected'
                WHERE stream_key=? AND expires>=? AND state IN ('dialing','ringing','unknown')
                AND (sid IS NULL OR sid=?) RETURNING *""", (sid, key, time.time(), sid)).fetchone()

    def set_state(self, call_id, state, allowed, reply=None):
        placeholders = ",".join("?" for _ in allowed)
        with self.db:
            self.db.execute(f"UPDATE calls SET state=?, reply=? WHERE id=? AND state IN ({placeholders})",
                            (state, reply, call_id, *allowed))

    def pending(self):
        with self.db:
            self.db.execute("""UPDATE calls SET state=CASE state WHEN 'dialing' THEN 'unknown'
                WHEN 'connected' THEN 'unverified' WHEN 'verified' THEN 'no_reply' ELSE 'expired' END
                WHERE expires<? AND state IN ('dialing','ringing','connected','verified')""", (time.time(),))
        return self.db.execute("SELECT id,sid FROM calls WHERE state='ringing' AND sid IS NOT NULL LIMIT 20").fetchall()

    def count_attempt(self, sid, caller, secret, threshold, window, now=None):
        now = time.time() if now is None else now
        caller_hash = hmac.new(secret.encode(), caller.encode(), hashlib.sha256).hexdigest()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("DELETE FROM attempts WHERE at<?", (now-max(window, 86400),))
            previous = self.db.execute("SELECT accepted FROM attempts WHERE sid=? AND caller=?", (sid, caller_hash)).fetchone()
            if previous:
                return bool(previous["accepted"])
            if self.db.execute("SELECT 1 FROM attempts WHERE sid=?", (sid,)).fetchone():
                return False
            count = self.db.execute("""SELECT count(*) FROM attempts WHERE caller=? AND at>=? AND rowid >
                COALESCE((SELECT max(rowid) FROM attempts WHERE caller=? AND accepted=1),0)""",
                (caller_hash, now-window, caller_hash)).fetchone()[0]
            allowed = count + 1 >= threshold
            self.db.execute("INSERT INTO attempts (sid,caller,at,accepted) VALUES (?,?,?,?)",
                            (sid, caller_hash, now, allowed))
            return allowed

    def open_inbound(self, sid, caller, secret, window):
        caller_hash = hmac.new(secret.encode(), caller.encode(), hashlib.sha256).hexdigest()
        with self.db:
            return bool(self.db.execute("""UPDATE attempts SET opened=1 WHERE sid=? AND caller=?
                AND accepted=1 AND opened=0 AND at>=?""", (sid, caller_hash, time.time()-window)).rowcount)

    def save_message(self, sid, caller, name, message):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)", (sid, caller, name, message, time.time()))

    def messages(self):
        return [dict(row) for row in self.db.execute(
            "SELECT caller,name,message,at FROM messages ORDER BY at DESC LIMIT 50")]

    def save_callback(self, conversation_id, name, phone, reason):
        now = time.time()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute("SELECT * FROM callbacks WHERE conversation_id=?", (conversation_id,)).fetchone()
            if previous and previous["state"] == "resolved":
                if (previous["name"], previous["phone"], previous["reason"]) != (name, phone, reason):
                    raise RequestConflict("This callback was already handled by staff")
                return dict(previous)
            self.db.execute("""INSERT INTO callbacks VALUES (?,?,?,?,?,'open',?,?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                name=excluded.name, phone=excluded.phone, reason=excluded.reason, updated=excluded.updated
            """, (str(uuid.uuid4()), conversation_id, name, phone, reason, now, now))
            return dict(self.db.execute("SELECT * FROM callbacks WHERE conversation_id=?", (conversation_id,)).fetchone())

    def callbacks(self, offset=0):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM callbacks ORDER BY created DESC, id DESC LIMIT 101 OFFSET ?", (offset,))]

    def resolve_callback(self, callback_id):
        with self.db:
            return self.db.execute("""UPDATE callbacks SET state='resolved', updated=?
                WHERE id=? RETURNING id,state""", (time.time(), callback_id)).fetchone()

    def record_conversation(self, conversation_id, event_type, agent_id, summary, status, at):
        with self.db:
            return bool(self.db.execute("INSERT OR IGNORE INTO conversations VALUES (?,?,?,?,?,?)",
                (conversation_id, event_type, agent_id, summary, status, at)).rowcount)

    def conversations(self):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM conversations ORDER BY at DESC LIMIT 100")]
