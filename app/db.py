"""SQLite 持久层：schema、连接/事务、状态快照读取、编号生成。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config
from .solver import AssignmentRow, FestivalState

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS films (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    seq        INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS judges (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    capacity   INTEGER NOT NULL CHECK (capacity BETWEEN 1 AND 30),
    is_active  INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 各人的可评片目（多对多）。
CREATE TABLE IF NOT EXISTS judge_films (
    judge_id TEXT NOT NULL REFERENCES judges(id) ON DELETE CASCADE,
    film_id  TEXT NOT NULL REFERENCES films(id)  ON DELETE CASCADE,
    PRIMARY KEY (judge_id, film_id)
);

-- 分工指派（指派号即 assignments.id，凭它交评语）。
CREATE TABLE IF NOT EXISTS assignments (
    id              TEXT PRIMARY KEY,
    film_id         TEXT NOT NULL REFERENCES films(id),
    judge_id        TEXT NOT NULL REFERENCES judges(id),
    status          TEXT NOT NULL CHECK (status IN ('pending','submitted','revoked')),
    review_text     TEXT,
    score           INTEGER CHECK (score IS NULL OR (score BETWEEN 0 AND 100)),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    submitted_at    TEXT,
    revoked_at      TEXT,
    revoke_reason   TEXT,
    reassignment_id TEXT
);

-- 同一 (片, 评委) 同时至多一条“有效”指派（pending/submitted）；
-- 撤销后旧行保留为历史，新指派可用新号再次建立。
CREATE UNIQUE INDEX IF NOT EXISTS ux_assignments_active_pair
    ON assignments (film_id, judge_id) WHERE status IN ('pending','submitted');

CREATE INDEX IF NOT EXISTS ix_assignments_film  ON assignments(film_id);
CREATE INDEX IF NOT EXISTS ix_assignments_judge ON assignments(judge_id);
CREATE INDEX IF NOT EXISTS ix_assignments_status ON assignments(status);

CREATE TABLE IF NOT EXISTS reassignments (
    id                   TEXT PRIMARY KEY,
    exiting_judge_id     TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('applied','infeasible')),
    reason               TEXT,
    revoked_exiting      INTEGER NOT NULL DEFAULT 0,
    revoked_incumbent    INTEGER NOT NULL DEFAULT 0,
    created_new          INTEGER NOT NULL DEFAULT 0,
    plan_json            TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    next INTEGER NOT NULL
);

-- 单次领阅链接（片方领取两份评语原文用）。
-- token 为随机不可猜令牌，出现在领取路径中；一条链接只认第一个成功领取的
-- 客户端领取编号 claim_id。首次领取时把回包（片名 + 两份评语原文）快照进
-- response_json：回包丢失后凭原 claim_id 重试永远返回首次内容；
-- 重置演示只把 status='issued' 的未领链接作废，'claimed' 行与快照保留
-- （见 seed.reset_to_demo），因此领过的链接在重置/重启后仍可幂等重试。
-- 注意：film_id 刻意不加外键——重置会删片并按同号重新播种，而已领链接
-- 及其快照必须跨重置存活。
CREATE TABLE IF NOT EXISTS review_links (
    token         TEXT PRIMARY KEY,
    film_id       TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('issued','claimed','revoked')),
    claim_id      TEXT,
    response_json TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    claimed_at    TEXT,
    revoked_at    TEXT,
    revoke_reason TEXT
);

CREATE INDEX IF NOT EXISTS ix_review_links_film   ON review_links(film_id);
CREATE INDEX IF NOT EXISTS ix_review_links_status ON review_links(status);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = str(db_path or config.DB_PATH)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def immediate_tx(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """串行化写事务：BEGIN IMMEDIATE 立即取写锁。

    评语提交与改派都走这里，保证“先交成的任务”不会被改派撤掉：
    若评语先提交，改派事务读到的就是 submitted 固定边；
    若改派先提交，评语的条件 UPDATE 会在已撤销行上命中 0 行并得到 410。
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：只读/普通请求连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_path: str | Path | None = None, seed: bool | None = None) -> None:
    """建表；库为空且允许播种时写入演示数据。"""
    do_seed = config.SEED_DEMO if seed is None else seed
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        if do_seed:
            count = conn.execute("SELECT COUNT(*) AS c FROM judges").fetchone()["c"]
            if count == 0:
                from .seed import seed_demo

                seed_demo(conn)
    finally:
        conn.close()


def next_id(conn: sqlite3.Connection, counter: str, prefix: str, width: int = 4) -> str:
    """在已持有写事务的连接上分配单调编号，如 A-0017 / R-001。"""
    conn.execute(
        "INSERT INTO counters(name, next) VALUES (?, 1) "
        "ON CONFLICT(name) DO UPDATE SET next = next + 1",
        (counter,),
    )
    n = conn.execute("SELECT next FROM counters WHERE name=?", (counter,)).fetchone()[0]
    return f"{prefix}-{n:0{width}d}"


def load_state(conn: sqlite3.Connection) -> FestivalState:
    films = [
        {"id": r["id"], "title": r["title"], "seq": r["seq"]}
        for r in conn.execute("SELECT id, title, seq FROM films ORDER BY seq, id")
    ]
    judges = [
        {
            "id": r["id"],
            "name": r["name"],
            "capacity": r["capacity"],
            "is_active": r["is_active"],
        }
        for r in conn.execute("SELECT id, name, capacity, is_active FROM judges ORDER BY id")
    ]
    eligibility: dict[str, set[str]] = {j["id"]: set() for j in judges}
    for r in conn.execute("SELECT judge_id, film_id FROM judge_films"):
        eligibility.setdefault(r["judge_id"], set()).add(r["film_id"])

    assignments = [
        AssignmentRow(
            id=r["id"],
            film_id=r["film_id"],
            judge_id=r["judge_id"],
            status=r["status"],
            review_text=r["review_text"],
            score=r["score"],
            submitted_at=r["submitted_at"],
        )
        for r in conn.execute("SELECT * FROM assignments ORDER BY created_at, id")
    ]
    return FestivalState(films=films, judges=judges, eligibility=eligibility, assignments=assignments)


def assignment_to_dict(r: sqlite3.Row | dict) -> dict:
    keys = (
        "id", "film_id", "judge_id", "status", "review_text", "score",
        "created_at", "submitted_at", "revoked_at", "revoke_reason", "reassignment_id",
    )
    return {k: r[k] for k in keys}
