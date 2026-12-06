import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path

from .domain import Delivery, Game


SCHEMA = """
CREATE TABLE IF NOT EXISTS games(
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    assembled INTEGER NOT NULL,
    capacity INTEGER NOT NULL,
    level TEXT NOT NULL,
    venue TEXT NOT NULL,
    starts_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    revision INTEGER NOT NULL DEFAULT 1,
    CHECK (capacity BETWEEN 2 AND 24 AND assembled BETWEEN 1 AND capacity - 1)
);
CREATE INDEX IF NOT EXISTS games_owner ON games(owner_id, created_at);
CREATE INDEX IF NOT EXISTS games_start ON games(status, starts_at);
CREATE TABLE IF NOT EXISTS joins(
    game_id TEXT NOT NULL REFERENCES games(id),
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY(game_id, user_id)
);
CREATE INDEX IF NOT EXISTS joins_user ON joins(user_id);
CREATE TABLE IF NOT EXISTS targets(
    chat_id INTEGER NOT NULL,
    topic_id INTEGER NOT NULL,
    PRIMARY KEY(chat_id, topic_id)
);
CREATE TABLE IF NOT EXISTS deliveries(
    game_id TEXT NOT NULL REFERENCES games(id),
    chat_id INTEGER NOT NULL,
    topic_id INTEGER NOT NULL,
    message_id INTEGER,
    done_revision INTEGER NOT NULL DEFAULT 0,
    next_try INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(game_id, chat_id, topic_id)
);
"""
GAME_SELECT = """
SELECT g.*, (SELECT COUNT(*) FROM joins j WHERE j.game_id=g.id) AS joined
FROM games g
"""


class SQLiteRepository:
    def __init__(self, path: Path):
        self.path = path

    def _open(self):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def _write(self):
        with closing(self._open()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _game(conn, game_id):
        row = conn.execute(GAME_SELECT + " WHERE g.id=?", (game_id,)).fetchone()
        return Game(**{key: row[key] for key in Game.__dataclass_fields__}) if row else None

    def get(self, game_id):
        with closing(self._open()) as conn:
            return self._game(conn, game_id)

    def enable(self, chat_id, topic_id):
        with self._write() as conn:
            conn.execute("INSERT OR IGNORE INTO targets VALUES (?, ?)", (chat_id, topic_id))

    def disable(self, chat_id, topic_id):
        with self._write() as conn:
            conn.execute("DELETE FROM targets WHERE chat_id=? AND topic_id=?", (chat_id, topic_id))
            conn.execute(
                "UPDATE deliveries SET disabled=1, error='Маршрут отключён' "
                "WHERE chat_id=? AND topic_id=? AND message_id IS NULL",
                (chat_id, topic_id),
            )

    def disable_chat(self, chat_id):
        with self._write() as conn:
            conn.execute("DELETE FROM targets WHERE chat_id=?", (chat_id,))
            conn.execute(
                "UPDATE deliveries SET disabled=1, error='Бот больше не в группе' "
                "WHERE chat_id=? AND disabled=0", (chat_id,)
            )

    def create(self, *, game_id, owner_id, assembled, capacity, level, venue, starts_at, now):
        with self._write() as conn:
            if self._game(conn, game_id):
                return "exists", 0
            if not now < starts_at <= now + 366 * 86400:
                return "expired", 0
            if conn.execute(
                "SELECT 1 FROM games WHERE owner_id=? AND created_at>? LIMIT 1",
                (owner_id, now - 60),
            ).fetchone():
                return "cooldown", 0
            targets = conn.execute("SELECT chat_id, topic_id FROM targets").fetchall()
            if not targets:
                return "no_targets", 0
            conn.execute(
                "INSERT INTO games(id, owner_id, assembled, capacity, level, venue, starts_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (game_id, owner_id, assembled, capacity, level, venue, starts_at, now),
            )
            conn.executemany(
                "INSERT INTO deliveries(game_id, chat_id, topic_id) VALUES(?,?,?)",
                [(game_id, row["chat_id"], row["topic_id"]) for row in targets],
            )
            return "created", len(targets)

    def membership(self, game_id, user_id, name, joining, now):
        with self._write() as conn:
            game = self._game(conn, game_id)
            if not game:
                return "missing", None
            if user_id == game.owner_id:
                return "owner", game
            if game.status != "active" or game.starts_at <= now:
                return "closed", game
            present = conn.execute(
                "SELECT 1 FROM joins WHERE game_id=? AND user_id=?", (game_id, user_id)
            ).fetchone()
            if joining:
                if present:
                    return "already", game
                if not game.open:
                    return "full", game
                conn.execute("INSERT INTO joins VALUES (?, ?, ?)", (game_id, user_id, name))
            else:
                if not present:
                    return "not_joined", game
                conn.execute("DELETE FROM joins WHERE game_id=? AND user_id=?", (game_id, user_id))
            self._revise(conn, game_id)
            return ("joined" if joining else "left"), self._game(conn, game_id)

    @staticmethod
    def _revise(conn, game_id):
        conn.execute("UPDATE games SET revision=revision+1 WHERE id=?", (game_id,))
        # A new revision should not bypass server-imposed flood-wait or retry delays.

    def cancel(self, game_id, user_id, now):
        with self._write() as conn:
            result = conn.execute(
                "UPDATE games SET status='cancelled', revision=revision+1 "
                "WHERE id=? AND owner_id=? AND status='active' AND starts_at>?",
                (game_id, user_id, now),
            )
            return bool(result.rowcount)

    def expire(self, now):
        with self._write() as conn:
            conn.execute(
                "UPDATE games SET status='expired', revision=revision+1 "
                "WHERE status='active' AND starts_at<=?", (now,)
            )

    def my_games(self, user_id):
        with closing(self._open()) as conn:
            rows = conn.execute(
                GAME_SELECT + " WHERE g.owner_id=? OR EXISTS("
                "SELECT 1 FROM joins j WHERE j.game_id=g.id AND j.user_id=?) "
                "ORDER BY (g.status='active') DESC, g.starts_at DESC LIMIT 12",
                (user_id, user_id),
            )
            return [Game(**{k: row[k] for k in Game.__dataclass_fields__}) for row in rows]

    def details(self, game_id, viewer_id):
        with closing(self._open()) as conn:
            own_join = bool(conn.execute(
                "SELECT 1 FROM joins WHERE game_id=? AND user_id=?", (game_id, viewer_id)
            ).fetchone())
            game = self._game(conn, game_id)
            if not game or game.owner_id != viewer_id:
                return own_join, [], None
            names = conn.execute(
                "SELECT user_id, name FROM joins WHERE game_id=? ORDER BY rowid", (game_id,)
            ).fetchall()
            counts = conn.execute(
                "SELECT COUNT(*) total, COALESCE(SUM(message_id IS NOT NULL),0) sent,"
                " COALESCE(SUM(disabled=1),0) failed FROM deliveries WHERE game_id=?", (game_id,)
            ).fetchone()
            return own_join, [tuple(row) for row in names], dict(counts)

    def pending(self, now, limit=25):
        with closing(self._open()) as conn:
            rows = conn.execute(
                "SELECT d.game_id, d.chat_id, d.topic_id, d.message_id, d.attempts "
                "FROM deliveries d JOIN games g ON g.id=d.game_id "
                "WHERE d.disabled=0 AND d.done_revision<g.revision AND d.next_try<=? "
                "ORDER BY (d.message_id IS NULL), d.next_try, d.rowid LIMIT ?", (now, limit)
            )
            return [Delivery(**dict(row)) for row in rows]

    def still_enabled(self, delivery):
        with closing(self._open()) as conn:
            return bool(conn.execute(
                "SELECT 1 FROM deliveries WHERE game_id=? AND chat_id=? AND topic_id=? AND disabled=0",
                (delivery.game_id, delivery.chat_id, delivery.topic_id),
            ).fetchone())

    def delivered(self, delivery, message_id, revision):
        with self._write() as conn:
            conn.execute(
                "UPDATE deliveries SET message_id=?, done_revision=?, attempts=0, next_try=0, error=NULL "
                "WHERE game_id=? AND chat_id=? AND topic_id=?",
                (message_id, revision, delivery.game_id, delivery.chat_id, delivery.topic_id),
            )

    def retry(self, delivery, next_try, reason, permanent=False):
        with self._write() as conn:
            conn.execute(
                "UPDATE deliveries SET attempts=attempts+1, next_try=?, error=?, disabled=? "
                "WHERE game_id=? AND chat_id=? AND topic_id=? AND disabled=0",
                (next_try, reason[:300], int(permanent), delivery.game_id,
                 delivery.chat_id, delivery.topic_id),
            )

