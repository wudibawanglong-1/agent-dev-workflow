"""Minimal 3-table SQLite state store (runs, proposals, watches) with WAL & short transactions."""
from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

SGT = timezone(timedelta(hours=8))

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    root_id TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'combat',
    workflow_key TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    skills_json TEXT NOT NULL DEFAULT '[]',
    cursor_json TEXT NOT NULL DEFAULT '{}',
    ended_at TEXT NOT NULL DEFAULT '',
    signals_json TEXT NOT NULL DEFAULT '{}',
    evaluated_cursor INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'scanned',
    retry_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE INDEX IF NOT EXISTS idx_runs_workflow ON runs(workflow_key);

CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    run_ids_json TEXT NOT NULL DEFAULT '[]',
    target TEXT NOT NULL,
    root_cause TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    base_sha TEXT NOT NULL DEFAULT '',
    patch_hash TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    pr_number INTEGER NOT NULL DEFAULT 0,
    pr_url TEXT NOT NULL DEFAULT '',
    merged_sha TEXT NOT NULL DEFAULT '',
    synced_sha TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pr_open',
    notify_json TEXT NOT NULL DEFAULT '{}',
    cooldown_until TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proposals_fp ON proposals(fingerprint);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);

CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL UNIQUE,
    target TEXT NOT NULL,
    effective_sha TEXT NOT NULL,
    baseline_json TEXT NOT NULL DEFAULT '{}',
    criteria_json TEXT NOT NULL DEFAULT '{}',
    required_samples INTEGER NOT NULL DEFAULT 3,
    observations_json TEXT NOT NULL DEFAULT '[]',
    deadline TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'watching',
    verdict_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(SGT).isoformat(timespec="seconds")


def parse_iso_utc(ts: str) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (including trailing 'Z' or offset) normalized to UTC."""
    raw = (ts or "").strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SGT)
    return parsed.astimezone(timezone.utc)


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(SCHEMA_SQL)

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                yield conn
        finally:
            conn.close()

    # --- KV ---
    def get_kv(self, key: str, default: str = "") -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, now_iso()),
            )

    def delete_kv(self, key: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM kv WHERE key=?", (key,))

    # --- Shared daily evaluation budget & failure retry tracking ---
    @staticmethod
    def _today_sgt_str(now_dt: Optional[datetime] = None) -> str:
        cur = now_dt.astimezone(SGT) if now_dt is not None else datetime.now(SGT)
        return cur.strftime("%Y-%m-%d")

    def get_daily_eval_count(self, date_str: Optional[str] = None) -> int:
        day = date_str or self._today_sgt_str()
        raw = self.get_kv(f"eval_budget:{day}")
        if not raw:
            return 0
        try:
            data = json.loads(raw)
            return int(data.get("count", 0))
        except (ValueError, TypeError, AttributeError):
            return 0

    def consume_daily_eval_budget(
        self,
        scope: str,
        fingerprint: str,
        *,
        date_str: Optional[str] = None,
    ) -> int:
        day = date_str or self._today_sgt_str()
        key = f"eval_budget:{day}"
        raw = self.get_kv(key)
        data: Dict[str, Any] = {"count": 0, "entries": []}
        if raw:
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    data = loaded
            except ValueError:
                pass
        count = int(data.get("count", 0)) + 1
        entries = list(data.get("entries") or [])[-19:]
        entries.append({"scope": scope, "fp": fingerprint, "at": now_iso()})
        self.set_kv(key, json.dumps({"count": count, "entries": entries}, ensure_ascii=False))
        return count

    def get_eval_failure(self, scope: str, fingerprint: str) -> Optional[Dict[str, Any]]:
        raw = self.get_kv(f"eval_fail:{scope}:{fingerprint}")
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def record_eval_failure(
        self,
        scope: str,
        fingerprint: str,
        *,
        failure_kind: str,
        error: str = "",
        max_attempts: Optional[int] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        prev = self.get_eval_failure(scope, fingerprint) or {}
        attempts = int(prev.get("attempts", 0)) + 1
        kind = (failure_kind or "error").strip().lower()
        cap = int(max_attempts) if max_attempts is not None else (2 if kind == "schema_error" else 3)
        exhausted = attempts >= cap

        cur = (now_dt.astimezone(SGT) if now_dt is not None else datetime.now(SGT))
        if exhausted:
            cooldown_hours = 24 * 7
        elif kind == "schema_error":
            cooldown_hours = 12 * attempts
        else:
            cooldown_hours = 6 * attempts
        cooldown_until = (cur + timedelta(hours=cooldown_hours)).isoformat(timespec="seconds")

        rec: Dict[str, Any] = {
            "attempts": attempts,
            "max_attempts": cap,
            "last_failure_kind": kind,
            "last_error": (error or "")[:240],
            "last_attempt_at": cur.isoformat(timespec="seconds"),
            "cooldown_until": cooldown_until,
            "exhausted": exhausted,
        }
        self.set_kv(f"eval_fail:{scope}:{fingerprint}", json.dumps(rec, ensure_ascii=False))
        return rec

    def clear_eval_failure(self, scope: str, fingerprint: str) -> None:
        self.delete_kv(f"eval_fail:{scope}:{fingerprint}")

    def eval_failure_block_reason(
        self,
        scope: str,
        fingerprint: str,
        *,
        now_dt: Optional[datetime] = None,
    ) -> Optional[str]:
        rec = self.get_eval_failure(scope, fingerprint)
        if not rec:
            return None
        if rec.get("exhausted"):
            return "eval_retry_exhausted"
        cd_dt = parse_iso_utc(str(rec.get("cooldown_until") or ""))
        cur_utc = (now_dt.astimezone(timezone.utc) if now_dt is not None else datetime.now(timezone.utc))
        if cd_dt is not None and cd_dt > cur_utc:
            return "eval_failure_cooldown"
        return None
    # --- Runs ---
    def get_run(self, source: str, source_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE source=? AND source_id=?", (source, source_id)
            ).fetchone()
            return dict(row) if row else None

    def get_run_cursor_map(self, source: str) -> Dict[str, Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT source_id, origin, cursor_json, status, evaluated_cursor FROM runs WHERE source=?",
                (source,),
            ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            out[r["source_id"]] = {
                "origin": r["origin"],
                "cursor": json.loads(r["cursor_json"] or "{}"),
                "status": r["status"],
                "evaluated_cursor": r["evaluated_cursor"],
            }
        return out

    def register_evaluation_run(self, source: str, source_id: str) -> None:
        """Pre-register a flywheel evaluation session before spawning to guarantee anti-self-loop."""
        ts = now_iso()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO runs(source, source_id, origin, status, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(source, source_id) DO UPDATE SET origin='evaluation', status='ignored', updated_at=excluded.updated_at",
                (source, source_id, "evaluation", "ignored", ts),
            )

    def upsert_run(self, record: Dict[str, Any]) -> None:
        ts = now_iso()
        cursor = record.get("cursor") or {}
        new_max_step = int(cursor.get("max_step") or 0)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO runs(
                    source, source_id, root_id, origin, workflow_key, stage,
                    skills_json, cursor_json, ended_at, signals_json,
                    evaluated_cursor, status, retry_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source, source_id) DO UPDATE SET
                    root_id=excluded.root_id,
                    origin=CASE WHEN runs.origin='evaluation' THEN 'evaluation' ELSE excluded.origin END,
                    workflow_key=excluded.workflow_key,
                    stage=excluded.stage,
                    skills_json=excluded.skills_json,
                    cursor_json=excluded.cursor_json,
                    ended_at=excluded.ended_at,
                    signals_json=excluded.signals_json,
                    status=CASE
                        WHEN runs.origin='evaluation' THEN 'ignored'
                        WHEN runs.status IN ('evaluated', 'failed_exhausted') AND ? <= runs.evaluated_cursor THEN runs.status
                        ELSE excluded.status
                    END,
                    updated_at=excluded.updated_at
                """,
                (
                    record["source"],
                    record["source_id"],
                    record.get("root_id", ""),
                    record.get("origin", "combat"),
                    record.get("workflow_key", ""),
                    record.get("stage", ""),
                    json.dumps(record.get("skills", []), ensure_ascii=False),
                    json.dumps(cursor, ensure_ascii=False),
                    record.get("ended_at", ""),
                    json.dumps(record.get("signals", {}), ensure_ascii=False),
                    int(record.get("evaluated_cursor", 0)),
                    record.get("status", "scanned"),
                    record.get("retry_at", ""),
                    ts,
                    new_max_step,
                ),
            )

    def list_runs(
        self,
        *,
        status: Optional[str] = None,
        workflow_key: Optional[str] = None,
        exclude_ignored: bool = False,
        limit: Optional[int] = 50,
    ) -> List[Dict[str, Any]]:
        clauses = ["origin = 'combat'"]
        params: List[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if exclude_ignored:
            clauses.append("status != 'ignored'")
        if workflow_key:
            clauses.append("workflow_key = ?")
            params.append(workflow_key)
        sql = f"SELECT * FROM runs WHERE {' AND '.join(clauses)} ORDER BY ended_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def mark_run_status(
        self,
        source: str,
        source_id: str,
        status: str,
        *,
        evaluated_cursor: Optional[int] = None,
        retry_at: str = "",
        snapshot_cursor: Optional[int] = None,
    ) -> None:
        ts = now_iso()
        with self._conn() as conn:
            if evaluated_cursor is not None and status in ("evaluated", "failed_exhausted"):
                # Atomic guard against concurrent scan race: if cursor.max_step already advanced
                # beyond evaluated_cursor, preserve status='scanned' so new evidence is never swallowed.
                conn.execute(
                    """
                    UPDATE runs
                    SET status = CASE
                            WHEN COALESCE(CAST(json_extract(cursor_json, '$.max_step') AS INTEGER), 0) > ? THEN 'scanned'
                            ELSE ?
                        END,
                        evaluated_cursor = MAX(evaluated_cursor, ?),
                        retry_at = CASE
                            WHEN COALESCE(CAST(json_extract(cursor_json, '$.max_step') AS INTEGER), 0) > ? THEN ''
                            ELSE ?
                        END,
                        updated_at = ?
                    WHERE source = ? AND source_id = ?
                    """,
                    (
                        evaluated_cursor,
                        status,
                        evaluated_cursor,
                        evaluated_cursor,
                        retry_at,
                        ts,
                        source,
                        source_id,
                    ),
                )
            elif status == "retry" and snapshot_cursor is not None:
                # Atomic guard: do not apply a stale retry cooldown if a concurrent scan already advanced cursor.max_step.
                conn.execute(
                    """
                    UPDATE runs
                    SET status = CASE
                            WHEN COALESCE(CAST(json_extract(cursor_json, '$.max_step') AS INTEGER), 0) > ? THEN 'scanned'
                            ELSE 'retry'
                        END,
                        retry_at = CASE
                            WHEN COALESCE(CAST(json_extract(cursor_json, '$.max_step') AS INTEGER), 0) > ? THEN ''
                            ELSE ?
                        END,
                        updated_at = ?
                    WHERE source = ? AND source_id = ?
                    """,
                    (
                        snapshot_cursor,
                        snapshot_cursor,
                        retry_at,
                        ts,
                        source,
                        source_id,
                    ),
                )
            elif evaluated_cursor is not None:
                conn.execute(
                    "UPDATE runs SET status=?, evaluated_cursor=MAX(evaluated_cursor, ?), retry_at=?, updated_at=? WHERE source=? AND source_id=?",
                    (status, evaluated_cursor, retry_at, ts, source, source_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET status=?, retry_at=?, updated_at=? WHERE source=? AND source_id=?",
                    (status, retry_at, ts, source, source_id),
                )

    # --- Proposals ---
    def next_proposal_id(self) -> str:
        with self._conn() as conn:
            n = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
        return f"FW-{n + 1:04d}"

    def active_or_cooling_proposal(self, fingerprint: str) -> Optional[Dict[str, Any]]:
        now = now_iso()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM proposals WHERE fingerprint=? AND (status='pr_open' OR (cooldown_until != '' AND cooldown_until > ?)) ORDER BY created_at DESC LIMIT 1",
                (fingerprint, now),
            ).fetchone()
            return dict(row) if row else None

    def upsert_proposal(self, prop: Dict[str, Any]) -> None:
        ts = now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO proposals(
                    id, fingerprint, run_ids_json, target, root_cause, hypothesis,
                    base_sha, patch_hash, branch, pr_number, pr_url, merged_sha,
                    synced_sha, status, notify_json, cooldown_until, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    branch=excluded.branch,
                    pr_number=excluded.pr_number,
                    pr_url=excluded.pr_url,
                    merged_sha=excluded.merged_sha,
                    synced_sha=excluded.synced_sha,
                    status=excluded.status,
                    notify_json=excluded.notify_json,
                    cooldown_until=excluded.cooldown_until,
                    updated_at=excluded.updated_at
                """,
                (
                    prop["id"],
                    prop["fingerprint"],
                    json.dumps(prop.get("run_ids", []), ensure_ascii=False),
                    prop["target"],
                    prop["root_cause"],
                    prop["hypothesis"],
                    prop.get("base_sha", ""),
                    prop.get("patch_hash", ""),
                    prop.get("branch", ""),
                    int(prop.get("pr_number", 0)),
                    prop.get("pr_url", ""),
                    prop.get("merged_sha", ""),
                    prop.get("synced_sha", ""),
                    prop.get("status", "pr_open"),
                    json.dumps(prop.get("notify", {}), ensure_ascii=False),
                    prop.get("cooldown_until", ""),
                    prop.get("created_at", ts),
                    ts,
                ),
            )

    def get_proposal(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
            return dict(row) if row else None

    def list_proposals(self, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM proposals WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM proposals ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r) for r in rows]

    # --- Watches ---
    def upsert_watch(self, watch: Dict[str, Any]) -> None:
        ts = now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO watches(
                    proposal_id, target, effective_sha, baseline_json, criteria_json,
                    required_samples, observations_json, deadline, status, verdict_json, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(proposal_id) DO UPDATE SET
                    observations_json=excluded.observations_json,
                    status=excluded.status,
                    verdict_json=excluded.verdict_json,
                    updated_at=excluded.updated_at
                """,
                (
                    watch["proposal_id"],
                    watch["target"],
                    watch["effective_sha"],
                    json.dumps(watch.get("baseline", {}), ensure_ascii=False),
                    json.dumps(watch.get("criteria", {}), ensure_ascii=False),
                    int(watch.get("required_samples", 3)),
                    json.dumps(watch.get("observations", []), ensure_ascii=False),
                    watch["deadline"],
                    watch.get("status", "watching"),
                    json.dumps(watch.get("verdict", {}), ensure_ascii=False),
                    watch.get("created_at", ts),
                    ts,
                ),
            )

    def list_watches(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            if status:
                rows = conn.execute("SELECT * FROM watches WHERE status=? ORDER BY created_at DESC", (status,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM watches ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]
