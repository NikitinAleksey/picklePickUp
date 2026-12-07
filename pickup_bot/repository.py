import sqlite3
import time
from contextlib import contextmanager, closing
from pathlib import Path
from typing import Literal

from .domain import (
    DEFAULT_GAME_TITLE, Delivery, FeedbackMessage, Game, Participation, Player, PlayerNotice, Venue,
    ParticipationKind, PlayerNoticeKind,
    normalize_game_comment, normalize_game_title,
)
from .venues import normalize_maps_url, normalize_venue_name

GameRole = Literal["organizer", "participant", "pending"]
GameTextField = Literal["title", "comment"]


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
CREATE TABLE IF NOT EXISTS game_schedule(
    game_id TEXT PRIMARY KEY REFERENCES games(id),
    courts INTEGER NOT NULL CHECK(courts > 0),
    ends_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS venues(
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    name TEXT,
    submitted_by INTEGER NOT NULL,
    notice_message_id INTEGER,
    next_notice INTEGER NOT NULL DEFAULT 0,
    notice_attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS venue_names(
    url TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS organizers(
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS game_prices(
    game_id TEXT PRIMARY KEY REFERENCES games(id),
    price TEXT NOT NULL CHECK(length(price) BETWEEN 1 AND 120)
);
CREATE TABLE IF NOT EXISTS game_descriptions(
    game_id TEXT PRIMARY KEY REFERENCES games(id),
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 80),
    comment TEXT CHECK(comment IS NULL OR length(comment) BETWEEN 1 AND 500)
);
CREATE TABLE IF NOT EXISTS feedback(
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_name TEXT NOT NULL CHECK(length(user_name) BETWEEN 1 AND 120),
    text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 3000),
    created_at INTEGER NOT NULL,
    sent_message_id INTEGER,
    next_try INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE(user_id, message_id)
);
CREATE TABLE IF NOT EXISTS known_chats(
    chat_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    is_forum INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS venue_review_prompts(
    reviewer_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    venue_id INTEGER NOT NULL REFERENCES venues(id),
    PRIMARY KEY(reviewer_id, message_id)
);
CREATE TABLE IF NOT EXISTS joins(
    game_id TEXT NOT NULL REFERENCES games(id),
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY(game_id, user_id)
);
CREATE INDEX IF NOT EXISTS joins_user ON joins(user_id);
CREATE TABLE IF NOT EXISTS named_rosters(
    game_id TEXT PRIMARY KEY REFERENCES games(id)
);
CREATE TABLE IF NOT EXISTS participation(
    id INTEGER PRIMARY KEY,
    game_id TEXT NOT NULL REFERENCES games(id),
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 120),
    kind TEXT NOT NULL CHECK(kind IN ('request', 'invitation')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'accepted', 'declined', 'withdrawn'))
);
CREATE UNIQUE INDEX IF NOT EXISTS participation_pending ON participation(game_id, user_id) WHERE status='pending';
CREATE TABLE IF NOT EXISTS player_notices(
    id INTEGER PRIMARY KEY,
    participation_id INTEGER NOT NULL REFERENCES participation(id),
    kind TEXT NOT NULL,
    recipient_id INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    UNIQUE(participation_id, kind)
);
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
# The venue column contains either a URL or a name followed by a newline and URL.
GAME_SELECT = """
SELECT g.id, g.owner_id, CASE WHEN r.game_id IS NULL THEN g.assembled ELSE 0 END AS assembled,
       g.capacity, g.level, g.venue, g.starts_at, g.status, g.revision,
       (r.game_id IS NOT NULL) AS named_roster,
       s.courts, s.ends_at, COALESCE(v.name, n.name) AS venue_name,
       o.name AS owner_name, p.price AS estimated_price, d.title, d.comment,
       (SELECT COUNT(*) FROM joins j WHERE j.game_id=g.id) AS joined
FROM games g LEFT JOIN game_schedule s ON s.game_id=g.id
LEFT JOIN named_rosters r ON r.game_id=g.id
LEFT JOIN venue_names n ON n.url=substr(g.venue, instr(g.venue, char(10)) + 1)
LEFT JOIN venues v ON v.url=substr(g.venue, instr(g.venue, char(10)) + 1)
LEFT JOIN organizers o ON o.user_id=g.owner_id
LEFT JOIN game_prices p ON p.game_id=g.id
LEFT JOIN game_descriptions d ON d.game_id=g.id
"""


def _game_from_row(row: sqlite3.Row) -> Game:
    fields = {key: row[key] for key in Game.__dataclass_fields__}
    if fields["title"] is None:
        fields["title"] = DEFAULT_GAME_TITLE
    fields["named_roster"] = bool(fields["named_roster"])
    return Game(**fields)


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
        return _game_from_row(row) if row else None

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

    def create(self, *, game_id, owner_id, assembled=None, capacity, level, venue, starts_at, now,
               courts: int | None = None, ends_at: int | None = None, owner_name: str | None = None,
               estimated_price: str | None = None, title: str = DEFAULT_GAME_TITLE, comment: str | None = None,
               owner_participates: bool | None = None, invitees: list[Player] | None = None):
        title = normalize_game_title(title)
        comment = normalize_game_comment(comment)
        named_roster = owner_participates is not None
        if named_roster:
            # Old installations enforce assembled >= 1. For named rosters this column
            # is a storage placeholder; GAME_SELECT counts actual members from joins.
            assembled = 1
        invitees = invitees or []
        if invitees and not named_roster:
            raise ValueError("Приглашения требуют поимённого состава.")
        if len({p.user_id for p in invitees}) != len(invitees) or any(p.user_id == owner_id for p in invitees):
            raise ValueError("Участники приглашений не должны повторяться или включать организатора.")
        if len(invitees) + int(bool(owner_participates)) > capacity:
            raise ValueError("Число приглашений превышает максимальный состав.")
        if assembled is None or not 1 <= assembled < capacity <= 24:
            raise ValueError("Нужно свободное место; максимальный состав — от 2 до 24 человек.")
        if courts is not None or ends_at is not None:
            if courts is None or courts < 1 or ends_at is None:
                raise ValueError("Укажи количество кортов и время окончания.")
            if starts_at % 1800 or ends_at % 1800 or not starts_at < ends_at <= starts_at + 86400:
                raise ValueError("Время выбирается с шагом 30 минут; длительность — не больше суток.")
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
            if owner_name is not None:
                owner_name = " ".join(owner_name.split())
                if not 1 <= len(owner_name) <= 120:
                    raise ValueError("Имя организатора должно содержать от 1 до 120 символов.")
                conn.execute("INSERT INTO organizers VALUES (?,?) ON CONFLICT(user_id) "
                             "DO UPDATE SET name=excluded.name", (owner_id, owner_name))
            conn.execute(
                "INSERT INTO games(id, owner_id, assembled, capacity, level, venue, starts_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (game_id, owner_id, assembled, capacity, level, venue, starts_at, now),
            )
            if courts is not None:
                conn.execute("INSERT INTO game_schedule VALUES (?,?,?)", (game_id, courts, ends_at))
            if estimated_price is not None:
                conn.execute("INSERT INTO game_prices VALUES (?,?)", (game_id, estimated_price))
            conn.execute("INSERT INTO game_descriptions VALUES (?,?,?)", (game_id, title, comment))
            if named_roster:
                conn.execute("INSERT INTO named_rosters VALUES (?)", (game_id,))
                if owner_participates:
                    conn.execute("INSERT INTO joins VALUES (?,?,?)", (game_id, owner_id, owner_name or "Организатор"))
                for player in invitees:
                    self._add_participation(conn, game_id, player, "invitation", player.user_id)
            conn.executemany(
                "INSERT INTO deliveries(game_id, chat_id, topic_id) VALUES(?,?,?)",
                [(game_id, row["chat_id"], row["topic_id"]) for row in targets],
            )
            return "created", len(targets)

    def save_organizer_name(self, user_id: int, name: str) -> str:
        name = " ".join(name.split())
        if not 1 <= len(name) <= 120:
            raise ValueError("Имя организатора должно содержать от 1 до 120 символов.")
        with self._write() as conn:
            inserted = conn.execute("INSERT OR IGNORE INTO organizers VALUES (?,?)", (user_id, name))
            if inserted.rowcount:
                conn.execute("UPDATE games SET revision=revision+1 WHERE owner_id=? AND status='active'", (user_id,))
            return conn.execute("SELECT name FROM organizers WHERE user_id=?", (user_id,)).fetchone()[0]

    def upcoming(self, now: int, offset: int = 0, limit: int = 9) -> list[Game]:
        with closing(self._open()) as conn:
            rows = conn.execute(
                GAME_SELECT + " WHERE g.status='active' AND g.starts_at>? "
                "ORDER BY g.starts_at, g.id LIMIT ? OFFSET ?", (now, limit, offset),
            )
            return [_game_from_row(row) for row in rows]

    def remember_chat(self, chat_id: int, title: str, is_forum: bool) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO known_chats VALUES (?,?,?) ON CONFLICT(chat_id) "
                "DO UPDATE SET title=excluded.title, is_forum=excluded.is_forum",
                (chat_id, title[:255], is_forum),
            )

    def destinations(self) -> list[tuple[int, int, str]]:
        with closing(self._open()) as conn:
            rows = conn.execute(
                "SELECT t.chat_id, t.topic_id, COALESCE(c.title, 'Группа') "
                "FROM targets t LEFT JOIN known_chats c ON c.chat_id=t.chat_id "
                "ORDER BY t.chat_id, t.topic_id"
            )
            return [tuple(row) for row in rows]

    def submit_venue(self, url: str, user_id: int) -> Venue:
        url = normalize_maps_url(url)
        with self._write() as conn:
            conn.execute("INSERT OR IGNORE INTO venues(url, submitted_by) VALUES (?,?)", (url, user_id))
            row = conn.execute(
                "SELECT id, url, name, submitted_by, notice_attempts FROM venues WHERE url=?", (url,),
            ).fetchone()
            return Venue(**dict(row))

    def venue(self, venue_id: int) -> Venue | None:
        with closing(self._open()) as conn:
            row = conn.execute(
                "SELECT id, url, name, submitted_by, notice_attempts FROM venues WHERE id=?", (venue_id,),
            ).fetchone()
            return Venue(**dict(row)) if row else None

    def venue_name(self, url: str) -> str | None:
        with closing(self._open()) as conn:
            row = conn.execute(
                "SELECT name FROM venues WHERE url=? AND name IS NOT NULL "
                "UNION ALL SELECT name FROM venue_names WHERE url=? LIMIT 1", (url, url),
            ).fetchone()
            return row[0] if row else None

    def save_venue_name(self, url: str, name: str) -> str:
        name = normalize_venue_name(name)
        with self._write() as conn:
            conn.execute("INSERT OR IGNORE INTO venue_names VALUES (?,?)", (url, name))
            return conn.execute("SELECT name FROM venue_names WHERE url=?", (url,)).fetchone()[0]

    def approved_venues(self, offset: int = 0, limit: int = 9) -> list[Venue]:
        with closing(self._open()) as conn:
            rows = conn.execute(
                "SELECT id, url, name, submitted_by, notice_attempts FROM venues "
                "WHERE name IS NOT NULL ORDER BY name, id LIMIT ? OFFSET ?", (limit, offset),
            )
            return [Venue(**dict(row)) for row in rows]

    def approve_venue(self, venue_id: int, name: str) -> bool:
        name = " ".join(name.split())
        if not 1 <= len(name) <= 80:
            raise ValueError("Название должно содержать от 1 до 80 символов.")
        with self._write() as conn:
            result = conn.execute("UPDATE venues SET name=? WHERE id=? AND name IS NULL", (name, venue_id))
            if result.rowcount:
                conn.execute(
                    "INSERT INTO venue_names(url, name) SELECT url, ? FROM venues WHERE id=? "
                    "ON CONFLICT(url) DO UPDATE SET name=excluded.name", (name, venue_id),
                )
            return bool(result.rowcount)

    def remember_venue_review(self, reviewer_id: int, message_id: int, venue_id: int) -> None:
        with self._write() as conn:
            conn.execute("INSERT INTO venue_review_prompts VALUES (?,?,?)", (reviewer_id, message_id, venue_id))

    def venue_review(self, reviewer_id: int, message_id: int) -> int | None:
        with closing(self._open()) as conn:
            row = conn.execute(
                "SELECT venue_id FROM venue_review_prompts WHERE reviewer_id=? AND message_id=?",
                (reviewer_id, message_id),
            ).fetchone()
            return row[0] if row else None

    def pending_venues(self, now: int) -> list[Venue]:
        with closing(self._open()) as conn:
            rows = conn.execute(
                "SELECT id, url, name, submitted_by, notice_attempts FROM venues "
                "WHERE name IS NULL AND notice_message_id IS NULL AND next_notice<=? ORDER BY id LIMIT 10",
                (now,),
            )
            return [Venue(**dict(row)) for row in rows]

    def venue_notified(self, venue_id: int, message_id: int) -> None:
        with self._write() as conn:
            conn.execute("UPDATE venues SET notice_message_id=? WHERE id=?", (message_id, venue_id))

    def retry_venue_notice(self, venue_id: int, next_try: int) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE venues SET next_notice=?, notice_attempts=notice_attempts+1 WHERE id=?",
                (next_try, venue_id),
            )

    def create_feedback(self, user_id: int, message_id: int, user_name: str, text: str, now: int) -> int:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO feedback(user_id, message_id, user_name, text, created_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(user_id, message_id) DO NOTHING", (user_id, message_id, user_name, text, now),
            )
            return conn.execute("SELECT id FROM feedback WHERE user_id=? AND message_id=?",
                                (user_id, message_id)).fetchone()[0]

    def pending_feedback(self, now: int) -> list[FeedbackMessage]:
        with closing(self._open()) as conn:
            rows = conn.execute(
                "SELECT id, user_id, user_name, text, created_at, attempts FROM feedback "
                "WHERE sent_message_id IS NULL AND next_try<=? ORDER BY id LIMIT 10", (now,),
            )
            return [FeedbackMessage(**dict(row)) for row in rows]

    def feedback_delivered(self, feedback_id: int, message_id: int) -> None:
        with self._write() as conn:
            conn.execute("UPDATE feedback SET sent_message_id=? WHERE id=?", (message_id, feedback_id))

    def retry_feedback(self, feedback_id: int, next_try: int) -> None:
        with self._write() as conn:
            conn.execute("UPDATE feedback SET next_try=?, attempts=attempts+1 WHERE id=?", (next_try, feedback_id))

    def membership(self, game_id, user_id, name, joining, now):
        player = Player(user_id=user_id, name=name)
        with self._write() as conn:
            game = self._game(conn, game_id)
            if not game:
                return "missing", None
            owner = user_id == game.owner_id
            if owner and not game.named_roster:
                return "owner", game
            if game.status != "active" or game.starts_at <= now:
                return "closed", game
            present = conn.execute(
                "SELECT 1 FROM joins WHERE game_id=? AND user_id=?", (game_id, user_id)
            ).fetchone()
            if joining:
                if present:
                    return "already", game
                pending = conn.execute(
                    "SELECT kind FROM participation WHERE game_id=? AND user_id=? AND status='pending'",
                    (game_id, user_id),
                ).fetchone()
                if pending:
                    return ("requested" if pending[0] == "request" else "invited"), game
                if not game.open:
                    return "full", game
                if not owner:
                    self._add_participation(conn, game_id, player, "request", game.owner_id)
                    return "requested", game
                conn.execute("INSERT INTO joins VALUES (?, ?, ?)", (game_id, user_id, player.name))
            else:
                withdrawn = conn.execute("UPDATE participation SET status='withdrawn' "
                                         "WHERE game_id=? AND user_id=? AND status='pending'", (game_id, user_id))
                if not present:
                    return ("withdrawn" if withdrawn.rowcount else "not_joined"), game
                conn.execute("DELETE FROM joins WHERE game_id=? AND user_id=?", (game_id, user_id))
            self._revise(conn, game_id)
            return ("joined" if joining else "left"), self._game(conn, game_id)

    @staticmethod
    def _queue_player_notice(conn, participation_id: int, kind: PlayerNoticeKind, recipient_id: int) -> None:
        conn.execute("INSERT OR IGNORE INTO player_notices(participation_id, kind, recipient_id) VALUES (?,?,?)",
                     (participation_id, kind, recipient_id))

    @classmethod
    def _add_participation(cls, conn, game_id: str, player: Player, kind: ParticipationKind, recipient_id: int) -> None:
        row = conn.execute("INSERT INTO participation(game_id, user_id, name, kind) VALUES (?,?,?,?)",
                           (game_id, player.user_id, player.name, kind))
        cls._queue_player_notice(conn, row.lastrowid, kind, recipient_id)

    def participation(self, participation_id: int) -> Participation | None:
        with closing(self._open()) as conn:
            row = conn.execute("SELECT * FROM participation WHERE id=?", (participation_id,)).fetchone()
            return Participation(**dict(row)) if row else None

    def is_latest_participation(self, item: Participation) -> bool:
        with closing(self._open()) as conn:
            return conn.execute(
                "SELECT 1 FROM participation WHERE game_id=? AND user_id=? AND id>? LIMIT 1",
                (item.game_id, item.user_id, item.id),
            ).fetchone() is None

    def pending_participants(self, game_id: str, viewer_id: int) -> list[Participation]:
        with closing(self._open()) as conn:
            rows = conn.execute(
                "SELECT p.* FROM participation p JOIN games g ON g.id=p.game_id "
                "WHERE p.game_id=? AND p.status='pending' AND (g.owner_id=? OR p.user_id=?) ORDER BY p.id",
                (game_id, viewer_id, viewer_id),
            )
            return [Participation(**dict(row)) for row in rows]

    def invite(self, game_id: str, owner_id: int, players: list[Player], now: int) -> str:
        if not 1 <= len(players) <= 10:
            raise ValueError("Выбери от 1 до 10 участников за один раз.")
        with self._write() as conn:
            game = self._game(conn, game_id)
            if game is None or game.owner_id != owner_id:
                return "forbidden"
            if game.status != "active" or game.starts_at <= now:
                return "closed"
            if not game.open:
                return "full"
            count = 0
            for player in players:
                if player.user_id == owner_id:
                    continue
                if conn.execute("SELECT 1 FROM joins WHERE game_id=? AND user_id=?",
                                (game_id, player.user_id)).fetchone():
                    continue
                if conn.execute("SELECT 1 FROM participation WHERE game_id=? AND user_id=? AND status='pending'",
                                (game_id, player.user_id)).fetchone():
                    continue
                self._add_participation(conn, game_id, player, "invitation", player.user_id)
                count += 1
            return "invited" if count else "unchanged"

    def decide_participation(self, participation_id: int, actor_id: int, accept: bool, now: int) -> str:
        with self._write() as conn:
            row = conn.execute("SELECT * FROM participation WHERE id=?", (participation_id,)).fetchone()
            if row is None:
                return "missing"
            item = Participation(**dict(row))
            game = self._game(conn, item.game_id)
            decision_maker = game.owner_id if item.kind == "request" else item.user_id
            if actor_id != decision_maker:
                return "forbidden"
            if item.status != "pending":
                return "processed"
            if game.status != "active" or game.starts_at <= now:
                return "closed"
            if accept:
                if not game.open:
                    return "full"
                conn.execute("INSERT INTO joins VALUES (?,?,?)", (game.id, item.user_id, item.name))
                self._revise(conn, game.id)
            status = "accepted" if accept else "declined"
            conn.execute("UPDATE participation SET status=? WHERE id=?", (status, item.id))
            recipient = item.user_id if item.kind == "request" else game.owner_id
            self._queue_player_notice(conn, item.id, status, recipient)
            return status

    def pending_player_notices(self, now: int) -> list[PlayerNotice]:
        with closing(self._open()) as conn:
            rows = conn.execute(
                "SELECT id, participation_id, kind, recipient_id, attempts FROM player_notices "
                "WHERE done=0 AND next_try<=? ORDER BY id LIMIT 20", (now,),
            )
            return [PlayerNotice(**dict(row)) for row in rows]

    def finish_player_notice(self, notice_id: int) -> None:
        with self._write() as conn:
            conn.execute("UPDATE player_notices SET done=1 WHERE id=?", (notice_id,))

    def retry_player_notice(self, notice_id: int, next_try: int) -> None:
        with self._write() as conn:
            conn.execute("UPDATE player_notices SET next_try=?, attempts=attempts+1 WHERE id=?", (next_try, notice_id))

    def invitation_unreachable(self, notice: PlayerNotice) -> None:
        with self._write() as conn:
            row = conn.execute("SELECT g.owner_id FROM participation p JOIN games g ON g.id=p.game_id WHERE p.id=?",
                               (notice.participation_id,)).fetchone()
            conn.execute("UPDATE player_notices SET done=1 WHERE id=?", (notice.id,))
            if row:
                self._queue_player_notice(conn, notice.participation_id, "share_invitation", row[0])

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

    def my_games(self, user_id: int, role: GameRole, offset: int = 0, limit: int = 9) -> list[Game]:
        if role == "organizer":
            condition = "g.owner_id=?"
            parameters = (user_id, limit, offset)
        elif role == "participant":
            condition = ("g.owner_id<>? AND EXISTS("
                         "SELECT 1 FROM joins j WHERE j.game_id=g.id AND j.user_id=?)")
            parameters = (user_id, user_id, limit, offset)
        elif role == "pending":
            condition = ("g.status='active' AND g.starts_at>? AND EXISTS(SELECT 1 FROM participation p "
                         "WHERE p.game_id=g.id AND p.user_id=? AND p.status='pending')")
            parameters = (int(time.time()), user_id, limit, offset)
        else:
            raise ValueError("Неизвестная роль в игре.")
        with closing(self._open()) as conn:
            rows = conn.execute(
                GAME_SELECT + " WHERE " + condition +
                " ORDER BY (g.status='active') DESC, g.starts_at DESC, g.id LIMIT ? OFFSET ?",
                parameters,
            )
            return [_game_from_row(row) for row in rows]

    def update_game_text(self, game_id: str, owner_id: int, field: GameTextField,
                         value: str | None, now: int) -> str:
        if field == "title":
            if value is None:
                raise ValueError("У игры должно быть название.")
            value = normalize_game_title(value)
        elif field == "comment":
            value = normalize_game_comment(value)
        else:
            raise ValueError("Неизвестное поле игры.")
        with self._write() as conn:
            game = self._game(conn, game_id)
            if game is None:
                return "missing"
            if game.owner_id != owner_id:
                return "forbidden"
            if game.status != "active" or game.starts_at <= now:
                return "closed"
            if getattr(game, field) == value:
                return "unchanged"
            title = value if field == "title" else game.title
            comment = value if field == "comment" else game.comment
            conn.execute(
                "INSERT INTO game_descriptions VALUES (?,?,?) ON CONFLICT(game_id) "
                "DO UPDATE SET title=excluded.title, comment=excluded.comment", (game_id, title, comment),
            )
            self._revise(conn, game_id)
            return "updated"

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

