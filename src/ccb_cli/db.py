"""SQLite persistence layer for ccb-cli (WAL mode, atomic worker claim, Rule-5 reasoning logs)."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS races (
    race_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    short_name TEXT NOT NULL DEFAULT '',
    category INTEGER NOT NULL DEFAULT 2,
    start_time TEXT,
    end_time TEXT,
    race_url TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS challenges (
    id TEXT PRIMARY KEY,
    race_id TEXT NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'Unknown',
    score REAL NOT NULL DEFAULT 0,
    solves_count INTEGER NOT NULL DEFAULT 0,
    online INTEGER NOT NULL DEFAULT 1,
    description TEXT,
    hint TEXT,
    with_scene INTEGER NOT NULL DEFAULT 0,
    scene_config_json TEXT,
    attachment_url TEXT,
    attachment_name TEXT,
    extra_links_json TEXT,
    flag_type TEXT,
    is_answer_limit INTEGER NOT NULL DEFAULT 0,
    require_submit INTEGER NOT NULL DEFAULT 0,
    detail_fetched_at REAL,
    remote_solved INTEGER NOT NULL DEFAULT 0,
    solve_source TEXT,
    status TEXT NOT NULL DEFAULT 'todo',
    wrong_attempts INTEGER NOT NULL DEFAULT 0,
    skip_reason TEXT,
    worker_id TEXT,
    workspace_path TEXT,
    accumulated_sec REAL NOT NULL DEFAULT 0.0,
    active_session_start REAL,
    last_activity_at REAL,
    started_at REAL,
    solved_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_challenges_race ON challenges(race_id);
CREATE INDEX IF NOT EXISTS idx_challenges_status ON challenges(status);
CREATE INDEX IF NOT EXISTS idx_challenges_category ON challenges(category);
CREATE INDEX IF NOT EXISTS idx_challenges_worker ON challenges(worker_id);

CREATE TABLE IF NOT EXISTS active_scene (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    race_id TEXT NOT NULL,
    challenge_id TEXT NOT NULL,
    worker_id TEXT,
    target_url TEXT,
    domains_json TEXT,
    raw_info TEXT,
    started_at REAL,
    expires_at REAL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (challenge_id) REFERENCES challenges(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS active_scenes (
    challenge_id TEXT PRIMARY KEY,
    race_id TEXT NOT NULL,
    worker_id TEXT,
    target_url TEXT,
    domains_json TEXT,
    raw_info TEXT,
    started_at REAL,
    expires_at REAL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (challenge_id) REFERENCES challenges(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id TEXT NOT NULL,
    challenge_id TEXT NOT NULL,
    flag_submitted TEXT NOT NULL,
    is_correct INTEGER NOT NULL,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    score REAL,
    message TEXT,
    created_at REAL NOT NULL,
    FOREIGN KEY (challenge_id) REFERENCES challenges(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_attempts_challenge ON attempts(challenge_id, created_at DESC);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id TEXT,
    challenge_id TEXT,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC);

CREATE TABLE IF NOT EXISTS reasoning_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id TEXT NOT NULL,
    challenge_id TEXT,
    worker_id TEXT,
    stage TEXT NOT NULL DEFAULT 'analysis',
    summary TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    artifacts_json TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rlogs_race ON reasoning_logs(race_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_rlogs_chal ON reasoning_logs(challenge_id, created_at ASC);

CREATE TABLE IF NOT EXISTS notices (
    id TEXT PRIMARY KEY,
    race_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    notice_type TEXT NOT NULL DEFAULT '',
    created_time TEXT,
    fetched_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notices_race ON notices(race_id, fetched_at DESC);
"""


CATEGORY_ALIAS_MAP: dict[str, tuple[str, ...]] = {
    "crypto": ("crypto", "密码"),
    "web": ("web",),
    "pwn": ("pwn", "二进制"),
    "misc": ("misc", "杂项"),
    "reverse": ("reverse", "逆向"),
    "forensics": ("forensic", "取证", "应急"),
}


def _expand_category_tokens(spec: str | None) -> list[str]:
    if not spec:
        return []
    tokens: list[str] = []
    for raw in spec.split(","):
        t = raw.strip().lower()
        if not t:
            continue
        aliases = CATEGORY_ALIAS_MAP.get(t, (t,))
        for a in aliases:
            if a not in tokens:
                tokens.append(a)
    return tokens


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Migrate any legacy singleton active_scene row into multi-scene active_scenes
            try:
                old_rows = conn.execute("SELECT * FROM active_scene").fetchall()
                for r in old_rows:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO active_scenes(
                            challenge_id, race_id, worker_id, target_url, domains_json,
                            raw_info, started_at, expires_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            r["challenge_id"],
                            r["race_id"],
                            r["worker_id"],
                            r["target_url"],
                            r["domains_json"],
                            r["raw_info"],
                            r["started_at"],
                            r["expires_at"],
                            r["updated_at"],
                        ),
                    )
                if old_rows:
                    conn.execute("DELETE FROM active_scene")
            except sqlite3.OperationalError:
                pass

    # ---- meta ----

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def get_all_meta(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            return {r["key"]: r["value"] for r in rows}

    # ---- races ----

    def upsert_race(
        self,
        *,
        race_id: str,
        event_id: str,
        name: str,
        short_name: str = "",
        category: int = 2,
        start_time: str | None = None,
        end_time: str | None = None,
        race_url: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = now or time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO races(race_id, event_id, name, short_name, category, start_time, end_time, race_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(race_id) DO UPDATE SET
                    event_id = excluded.event_id,
                    name = excluded.name,
                    short_name = excluded.short_name,
                    category = excluded.category,
                    start_time = excluded.start_time,
                    end_time = excluded.end_time,
                    race_url = excluded.race_url,
                    updated_at = excluded.updated_at
                """,
                (race_id, event_id, name, short_name, category, start_time, end_time, race_url, ts),
            )

    def list_races(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM races ORDER BY start_time DESC, race_id ASC").fetchall()
            return [dict(r) for r in rows]

    def prune_stale_races(self, event_id: str, keep_race_ids: set[str]) -> int:
        """Remove delisted/test races for `event_id` that have zero local challenges synced."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT r.race_id FROM races r
                WHERE r.event_id = ?
                  AND NOT EXISTS (SELECT 1 FROM challenges c WHERE c.race_id = r.race_id)
                """,
                (event_id,),
            ).fetchall()
            to_del = [r["race_id"] for r in rows if r["race_id"] not in keep_race_ids]
            if not to_del:
                return 0
            placeholders = ",".join("?" for _ in to_del)
            cur = conn.execute(f"DELETE FROM races WHERE race_id IN ({placeholders})", to_del)
            return int(cur.rowcount)

    def get_race(self, race_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM races WHERE race_id = ?", (race_id,)).fetchone()
            return dict(row) if row else None

    # ---- challenges ----

    def upsert_challenge_summary(
        self,
        *,
        challenge_id: str,
        race_id: str,
        title: str,
        category: str,
        score: float = 0.0,
        solves_count: int = 0,
        online: bool = True,
        with_scene: bool = False,
        remote_solved: bool = False,
        now: float | None = None,
    ) -> None:
        ts = now or time.time()
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT status, remote_solved, solve_source, with_scene FROM challenges WHERE id = ?",
                (challenge_id,),
            ).fetchone()
            if existing is None:
                status = "solved" if remote_solved else "todo"
                solve_source = "history" if remote_solved else None
                conn.execute(
                    """
                    INSERT INTO challenges(
                        id, race_id, title, category, score, solves_count, online,
                        with_scene, remote_solved, solve_source, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        challenge_id,
                        race_id,
                        title,
                        category or "Unknown",
                        float(score),
                        int(solves_count),
                        1 if online else 0,
                        1 if with_scene else 0,
                        1 if remote_solved else 0,
                        solve_source,
                        status,
                        ts,
                    ),
                )
            else:
                if remote_solved:
                    new_remote = 1
                    new_status = "solved"
                    new_source = existing["solve_source"] or "history"
                elif existing["solve_source"] == "cli" and existing["status"] == "solved":
                    new_remote = 1
                    new_status = "solved"
                    new_source = "cli"
                elif existing["solve_source"] == "history" and existing["status"] == "solved":
                    # Self-heal false-positive remote_solved rows when live platform reports unsolved
                    new_remote = 0
                    new_status = "todo"
                    new_source = None
                else:
                    new_remote = 0
                    new_status = existing["status"]
                    new_source = existing["solve_source"]
                eff_scene = 1 if (existing["with_scene"] or with_scene) else 0
                conn.execute(
                    """
                    UPDATE challenges SET
                        race_id = ?,
                        title = ?,
                        category = ?,
                        score = ?,
                        solves_count = ?,
                        online = ?,
                        with_scene = ?,
                        remote_solved = ?,
                        solve_source = ?,
                        status = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        race_id,
                        title,
                        category or "Unknown",
                        float(score),
                        int(solves_count),
                        1 if online else 0,
                        eff_scene,
                        new_remote,
                        new_source,
                        new_status,
                        ts,
                        challenge_id,
                    ),
                )

    def update_challenge_detail(
        self,
        *,
        challenge_id: str,
        race_id: str,
        title: str | None = None,
        category: str | None = None,
        score: float | None = None,
        solves_count: int | None = None,
        description: str | None = None,
        hint: str | None = None,
        with_scene: bool = False,
        scene_config: dict[str, Any] | None = None,
        attachment_url: str | None = None,
        attachment_name: str | None = None,
        extra_links: list[str] | None = None,
        flag_type: str | None = None,
        is_answer_limit: bool = False,
        require_submit: bool = False,
        remote_solved: bool = False,
        now: float | None = None,
    ) -> None:
        ts = now or time.time()
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
            if row is None:
                status = "solved" if remote_solved else "todo"
                solve_source = "history" if remote_solved else None
                conn.execute(
                    """
                    INSERT INTO challenges(
                        id, race_id, title, category, score, solves_count,
                        description, hint, with_scene, scene_config_json,
                        attachment_url, attachment_name, extra_links_json,
                        flag_type, is_answer_limit, require_submit,
                        detail_fetched_at, remote_solved, solve_source, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        challenge_id,
                        race_id,
                        title or challenge_id,
                        category or "Unknown",
                        float(score or 0),
                        int(solves_count or 0),
                        description or "",
                        hint or "",
                        1 if with_scene else 0,
                        json.dumps(scene_config, ensure_ascii=False) if scene_config else None,
                        attachment_url,
                        attachment_name,
                        json.dumps(extra_links or [], ensure_ascii=False),
                        flag_type,
                        1 if is_answer_limit else 0,
                        1 if require_submit else 0,
                        ts,
                        1 if remote_solved else 0,
                        solve_source,
                        status,
                        ts,
                    ),
                )
            else:
                if remote_solved:
                    new_remote = 1
                    new_status = "solved"
                    new_source = row["solve_source"] or "history"
                elif row["solve_source"] == "cli" and row["status"] == "solved":
                    new_remote = 1
                    new_status = "solved"
                    new_source = "cli"
                elif row["solve_source"] == "history" and row["status"] == "solved":
                    new_remote = 0
                    new_status = "todo"
                    new_source = None
                else:
                    new_remote = 0
                    new_status = row["status"]
                    new_source = row["solve_source"]
                conn.execute(
                    """
                    UPDATE challenges SET
                        title = COALESCE(NULLIF(?, ''), title),
                        category = COALESCE(NULLIF(?, ''), category),
                        score = COALESCE(?, score),
                        solves_count = COALESCE(?, solves_count),
                        description = COALESCE(?, description),
                        hint = COALESCE(?, hint),
                        with_scene = ?,
                        scene_config_json = COALESCE(?, scene_config_json),
                        attachment_url = ?,
                        attachment_name = ?,
                        extra_links_json = ?,
                        flag_type = COALESCE(?, flag_type),
                        is_answer_limit = ?,
                        require_submit = ?,
                        detail_fetched_at = ?,
                        remote_solved = ?,
                        solve_source = ?,
                        status = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        title or "",
                        category or "",
                        score,
                        solves_count,
                        description,
                        hint,
                        1 if (with_scene or row["with_scene"]) else 0,
                        json.dumps(scene_config, ensure_ascii=False) if scene_config else None,
                        attachment_url if attachment_url is not None else row["attachment_url"],
                        attachment_name if attachment_name is not None else row["attachment_name"],
                        json.dumps(extra_links or [], ensure_ascii=False),
                        flag_type,
                        1 if is_answer_limit else 0,
                        1 if require_submit else 0,
                        ts,
                        new_remote,
                        new_source,
                        new_status,
                        ts,
                        challenge_id,
                    ),
                )

    def get_challenge(self, challenge_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
            return dict(row) if row else None

    def resolve_challenge(self, id_or_prefix: str, race_id: str | None = None) -> dict[str, Any] | None:
        """Look up by exact resource_id OR unique prefix (for convenient CLI typing)."""
        key = id_or_prefix.strip()
        if not key:
            return None
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM challenges WHERE id = ?", (key,)).fetchone()
            if row:
                return dict(row)
            params: list[Any] = [f"{key}%"]
            where = "id LIKE ?"
            if race_id:
                where += " AND race_id = ?"
                params.append(race_id)
            rows = conn.execute(f"SELECT * FROM challenges WHERE {where} LIMIT 5", params).fetchall()
            if len(rows) == 1:
                return dict(rows[0])
            return None

    def update_challenge_fields(self, challenge_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields.setdefault("updated_at", time.time())
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [challenge_id]
        with self.connect() as conn:
            conn.execute(f"UPDATE challenges SET {cols} WHERE id = ?", vals)

    def fetch_all_challenges(self, race_id: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if race_id:
                rows = conn.execute(
                    "SELECT * FROM challenges WHERE race_id = ? ORDER BY solves_count DESC, id ASC",
                    (race_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM challenges ORDER BY solves_count DESC, id ASC").fetchall()
            return [dict(r) for r in rows]

    def list_challenges(
        self,
        *,
        race_id: str | None = None,
        category: str | None = None,
        status: str | None = None,
        search: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        if race_id:
            where.append("race_id = ?")
            params.append(race_id)
        if category:
            where.append("LOWER(category) = ?")
            params.append(category.lower())
        if status:
            where.append("status = ?")
            params.append(status)
        if search:
            where.append("(LOWER(title) LIKE ? OR LOWER(id) LIKE ?)")
            like = f"%{search.lower()}%"
            params.extend([like, like])
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        with self.connect() as conn:
            total = conn.execute(f"SELECT COUNT(*) AS c FROM challenges {where_sql}", params).fetchone()["c"]
            rows = conn.execute(
                f"""
                SELECT * FROM challenges
                {where_sql}
                ORDER BY
                    CASE status
                        WHEN 'in_progress' THEN 0
                        WHEN 'paused' THEN 1
                        WHEN 'deferred' THEN 2
                        WHEN 'todo' THEN 3
                        WHEN 'skipped' THEN 4
                        WHEN 'given_up' THEN 5
                        WHEN 'solved' THEN 6
                        ELSE 7
                    END,
                    solves_count DESC,
                    score DESC,
                    id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return [dict(r) for r in rows], int(total)

    def get_in_progress_challenges(
        self, *, race_id: str | None = None, worker_id: str | None = None
    ) -> list[dict[str, Any]]:
        where = ["status = 'in_progress'"]
        params: list[Any] = []
        if race_id:
            where.append("race_id = ?")
            params.append(race_id)
        if worker_id is not None:
            where.append("worker_id = ?")
            params.append(worker_id)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM challenges WHERE {' AND '.join(where)} ORDER BY active_session_start ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def atomic_claim_next(
        self,
        *,
        race_id: str,
        worker_id: str,
        category: str | None = None,
        exclude_category: str | None = None,
        offline_only: bool = False,
        include_paused: bool = False,
        only_deferred: bool = False,
        first_blood: bool = False,
        strategy: str = "solves",
        min_solves: int = 0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically reserve one available challenge for `worker_id` under BEGIN IMMEDIATE lock."""
        ts = now or time.time()
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            conn.execute("BEGIN IMMEDIATE")
            if only_deferred:
                statuses: tuple[str, ...] = ("deferred",)
            else:
                statuses = ("paused", "todo") if include_paused else ("todo",)
            where: list[str] = [
                "race_id = ?",
                f"status IN ({','.join('?' for _ in statuses)})",
                "remote_solved = 0",
                "online = 1",
            ]
            params: list[Any] = [race_id, *statuses]
            eff_strategy = "first_blood" if first_blood else (strategy or "solves").strip().lower().replace("-", "_")
            if min_solves > 0 and eff_strategy == "solves":
                where.append("solves_count >= ?")
                params.append(min_solves)
            inc_tokens = _expand_category_tokens(category)
            if inc_tokens:
                sub = " OR ".join("LOWER(category) LIKE ?" for _ in inc_tokens)
                where.append(f"({sub})")
                params.extend(f"%{t}%" for t in inc_tokens)
            exc_tokens = _expand_category_tokens(exclude_category)
            if exc_tokens:
                for t in exc_tokens:
                    where.append("LOWER(category) NOT LIKE ?")
                    params.append(f"%{t}%")
            if offline_only:
                where.append("with_scene = 0")
                where.append("LOWER(category) NOT LIKE '%web%'")
                where.append("LOWER(category) NOT LIKE '%pwn%'")
            if eff_strategy == "roi":
                # Championship ROI order:
                # 1) 1-2 solves first (verified solvable + 2nd/3rd blood bonus still open!)
                # 2) 0 solves next (lowest score first -> fastest 1st blood)
                # 3) 3+ solves by dynamic ROI score / (1 + 0.08 * solves)
                order_sql = (
                    "CASE WHEN solves_count IN (1, 2) THEN 0 WHEN solves_count = 0 THEN 1 ELSE 2 END, "
                    "CASE WHEN solves_count IN (1, 2) THEN solves_count ELSE 0 END ASC, "
                    "CASE WHEN solves_count = 0 THEN score ELSE -(score * 1.0 / (1.0 + solves_count * 0.08)) END ASC, "
                    "solves_count DESC, id ASC"
                )
            elif eff_strategy == "first_blood":
                order_sql = "CASE WHEN solves_count = 0 THEN 0 ELSE 1 END, solves_count ASC, score ASC, id ASC"
            else:
                order_sql = "CASE status WHEN 'paused' THEN 0 ELSE 1 END, solves_count DESC, score ASC, id ASC"
            row = conn.execute(
                f"""
                SELECT * FROM challenges
                WHERE {' AND '.join(where)}
                ORDER BY {order_sql}
                LIMIT 1
                """,
                params,
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None

            cid = str(row["id"])
            started_at = row["started_at"] or ts
            conn.execute(
                """
                UPDATE challenges SET
                    status = 'in_progress',
                    worker_id = ?,
                    active_session_start = COALESCE(active_session_start, ?),
                    last_activity_at = ?,
                    started_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (worker_id, ts, ts, started_at, ts, cid),
            )
            claimed = conn.execute("SELECT * FROM challenges WHERE id = ?", (cid,)).fetchone()
            conn.execute("COMMIT")
            return dict(claimed) if claimed else None
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    # ---- active scene ----

    # ---- multi-scene pool & dynamic platform limit ----

    def get_scene_limit_config(self) -> dict[str, Any]:
        mode = (self.get_meta("scene_limit_mode", "auto") or "auto").strip().lower()
        if mode not in ("auto", "manual"):
            mode = "auto"
        raw_max = self.get_meta("scene_max_concurrent", "")
        discovered = self.get_meta("scene_limit_discovered", "0") == "1"
        reason = self.get_meta("scene_limit_reason", "") or ""
        soft_probe_cap = 3
        max_scenes: int | None = None
        if raw_max and raw_max.isdigit():
            max_scenes = max(1, min(8, int(raw_max)))
        if mode == "manual":
            effective = max_scenes if max_scenes is not None else 1
            label = f"手动上限 {effective}"
        elif discovered and max_scenes is not None:
            effective = max_scenes
            label = f"已自动探测上限 {effective}"
        else:
            effective = max_scenes if max_scenes is not None else soft_probe_cap
            label = f"自动探测 (试探上限 {effective})"
        return {
            "mode": mode,
            "max_scenes": max_scenes,
            "effective_limit": effective,
            "discovered": discovered,
            "reason": reason,
            "label": label,
        }

    def set_scene_limit_config(
        self,
        *,
        mode: str | None = None,
        max_scenes: int | None = None,
        discovered: bool | None = None,
        reason: str | None = None,
        clear_discovered: bool = False,
    ) -> dict[str, Any]:
        if mode is not None:
            self.set_meta("scene_limit_mode", "manual" if mode == "manual" else "auto")
        if max_scenes is not None:
            self.set_meta("scene_max_concurrent", str(max(1, min(8, int(max_scenes)))))
        elif clear_discovered:
            self.set_meta("scene_max_concurrent", "")
        if clear_discovered:
            self.set_meta("scene_limit_discovered", "0")
            self.set_meta("scene_limit_reason", "")
        elif discovered is not None:
            self.set_meta("scene_limit_discovered", "1" if discovered else "0")
        if reason is not None:
            self.set_meta("scene_limit_reason", reason[:160])
        return self.get_scene_limit_config()

    def list_active_scenes(self, race_id: str | None = None) -> list[dict[str, Any]]:
        where = "WHERE s.race_id = ?" if race_id else ""
        params = [race_id] if race_id else []
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.*, c.title AS challenge_title, c.category,
                       c.status AS challenge_status, c.worker_id AS challenge_worker_id
                FROM active_scenes s
                JOIN challenges c ON c.id = s.challenge_id
                {where}
                ORDER BY COALESCE(s.started_at, s.updated_at) ASC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def get_active_scene(self, challenge_id: str | None = None) -> dict[str, Any] | None:
        with self.connect() as conn:
            if challenge_id is not None:
                row = conn.execute(
                    """
                    SELECT s.*, c.title AS challenge_title, c.category,
                           c.status AS challenge_status, c.worker_id AS challenge_worker_id
                    FROM active_scenes s
                    JOIN challenges c ON c.id = s.challenge_id
                    WHERE s.challenge_id = ?
                    """,
                    (challenge_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT s.*, c.title AS challenge_title, c.category,
                           c.status AS challenge_status, c.worker_id AS challenge_worker_id
                    FROM active_scenes s
                    JOIN challenges c ON c.id = s.challenge_id
                    ORDER BY s.updated_at DESC
                    LIMIT 1
                    """
                ).fetchone()
            return dict(row) if row else None

    def set_active_scene(
        self,
        *,
        race_id: str,
        challenge_id: str,
        target_url: str | None,
        domains: list[dict[str, Any]] | None,
        raw_info: str | None,
        started_at: float | None,
        expires_at: float | None,
        worker_id: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = now or time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO active_scenes(
                    challenge_id, race_id, worker_id,
                    target_url, domains_json, raw_info, started_at, expires_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(challenge_id) DO UPDATE SET
                    race_id = excluded.race_id,
                    worker_id = COALESCE(excluded.worker_id, active_scenes.worker_id),
                    target_url = excluded.target_url,
                    domains_json = excluded.domains_json,
                    raw_info = excluded.raw_info,
                    started_at = COALESCE(excluded.started_at, active_scenes.started_at),
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                """,
                (
                    challenge_id,
                    race_id,
                    worker_id,
                    target_url,
                    json.dumps(domains or [], ensure_ascii=False),
                    raw_info,
                    started_at,
                    expires_at,
                    ts,
                ),
            )

    def clear_active_scene(self, challenge_id: str | None = None) -> None:
        with self.connect() as conn:
            if challenge_id is None:
                conn.execute("DELETE FROM active_scenes")
            else:
                conn.execute(
                    "DELETE FROM active_scenes WHERE challenge_id = ?",
                    (challenge_id,),
                )

    # ---- attempts, events, reasoning_logs, notices ----

    def record_attempt(
        self,
        *,
        race_id: str,
        challenge_id: str,
        flag_submitted: str,
        is_correct: bool,
        is_duplicate: bool = False,
        score: float | None = None,
        message: str = "",
        now: float | None = None,
    ) -> int:
        ts = now or time.time()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO attempts(race_id, challenge_id, flag_submitted, is_correct, is_duplicate, score, message, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (race_id, challenge_id, flag_submitted, 1 if is_correct else 0, 1 if is_duplicate else 0, score, message, ts),
            )
            return int(cur.lastrowid)

    def has_wrong_attempt(self, challenge_id: str, flag_submitted: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM attempts
                WHERE challenge_id = ?
                  AND flag_submitted = ?
                  AND is_correct = 0
                LIMIT 1
                """,
                (challenge_id, flag_submitted),
            ).fetchone()
            return row is not None

    def list_attempts(
        self, *, race_id: str | None = None, challenge_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if race_id:
            where.append("a.race_id = ?")
            params.append(race_id)
        if challenge_id:
            where.append("a.challenge_id = ?")
            params.append(challenge_id)
        wsql = f"WHERE {' AND '.join(where)}" if where else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT a.*, c.title AS challenge_title, c.category
                FROM attempts a
                LEFT JOIN challenges c ON c.id = a.challenge_id
                {wsql}
                ORDER BY a.created_at DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            return [dict(r) for r in rows]

    def log_event(
        self,
        event_type: str,
        message: str,
        *,
        race_id: str | None = None,
        challenge_id: str | None = None,
        details: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> int:
        ts = now or time.time()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events(race_id, challenge_id, event_type, message, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    race_id,
                    challenge_id,
                    event_type,
                    message,
                    json.dumps(details, ensure_ascii=False) if details else None,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def list_events(
        self, *, race_id: str | None = None, challenge_id: str | None = None, limit: int = 80
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if race_id:
            where.append("e.race_id = ?")
            params.append(race_id)
        if challenge_id:
            where.append("e.challenge_id = ?")
            params.append(challenge_id)
        wsql = f"WHERE {' AND '.join(where)}" if where else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT e.*, c.title AS challenge_title
                FROM events e
                LEFT JOIN challenges c ON c.id = e.challenge_id
                {wsql}
                ORDER BY e.created_at DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            return [dict(r) for r in rows]

    def add_reasoning_log(
        self,
        *,
        race_id: str,
        challenge_id: str | None,
        worker_id: str | None,
        stage: str,
        summary: str,
        content: str,
        artifacts: list[str] | None = None,
        now: float | None = None,
    ) -> int:
        ts = now or time.time()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO reasoning_logs(race_id, challenge_id, worker_id, stage, summary, content, artifacts_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    race_id,
                    challenge_id,
                    worker_id,
                    stage,
                    summary,
                    content,
                    json.dumps(artifacts or [], ensure_ascii=False) if artifacts else None,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def list_reasoning_logs(
        self, *, race_id: str | None = None, challenge_id: str | None = None, limit: int = 500
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if race_id:
            where.append("r.race_id = ?")
            params.append(race_id)
        if challenge_id:
            where.append("r.challenge_id = ?")
            params.append(challenge_id)
        wsql = f"WHERE {' AND '.join(where)}" if where else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT r.*, c.title AS challenge_title, c.category
                FROM reasoning_logs r
                LEFT JOIN challenges c ON c.id = r.challenge_id
                {wsql}
                ORDER BY r.created_at ASC, r.id ASC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            return [dict(r) for r in rows]

    def count_reasoning_logs(self, race_id: str | None = None) -> int:
        with self.connect() as conn:
            if race_id:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM reasoning_logs WHERE race_id = ?", (race_id,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS c FROM reasoning_logs").fetchone()
            return int(row["c"]) if row else 0

    def upsert_notice(
        self,
        *,
        notice_id: str,
        race_id: str,
        title: str,
        content: str,
        notice_type: str = "",
        created_time: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = now or time.time()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO notices(id, race_id, title, content, notice_type, created_time, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    content = excluded.content,
                    notice_type = excluded.notice_type,
                    created_time = excluded.created_time,
                    fetched_at = excluded.fetched_at
                """,
                (notice_id, race_id, title, content, notice_type, created_time, ts),
            )

    def list_notices(self, race_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if race_id:
                rows = conn.execute(
                    "SELECT * FROM notices WHERE race_id = ? ORDER BY created_time DESC, fetched_at DESC LIMIT ?",
                    (race_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM notices ORDER BY created_time DESC, fetched_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
