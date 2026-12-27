"""Unit tests for orch_stats.py AGY resumed-session incremental delta token recording."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ORCH_STATS_PATH = REPO_ROOT / "skills/workflow/orchestrator/scripts/orch_stats.py"


def _load_orch_stats():
    spec = importlib.util.spec_from_file_location("orch_stats_mod", ORCH_STATS_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


orch_stats = _load_orch_stats()


def _write_meta(tmp_dir: Path, name: str, payload: dict) -> Path:
    p = tmp_dir / name
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


class TestOrchStatsAgyDeltaTokens(unittest.TestCase):
    def test_three_turn_agy_session_stores_deltas_and_sums_to_exact_cumulative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "metrics.sqlite"
            sid = "sess-agy-3turn-01"

            m1 = _write_meta(root, "turn1.json", {
                "exit": 0,
                "status": "OK",
                "conversation_id": sid,
                "model": "gemini-4-neon-high",
                "mode": "accept-edits",
                "duration_seconds": 12.0,
                "num_turns": 3,
                "usage": {
                    "input_tokens": 1000,
                    "cache_read_tokens": 5000,
                    "output_tokens": 200,
                    "total_tokens": 1200,
                },
            })
            m2 = _write_meta(root, "turn2.json", {
                "exit": 0,
                "status": "OK",
                "conversation_id": sid,
                "model": "gemini-4-neon-high",
                "mode": "accept-edits",
                "duration_seconds": 8.0,
                "num_turns": 5,
                "usage": {
                    "input_tokens": 1650,
                    "cache_read_tokens": 8200,
                    "output_tokens": 350,
                    "total_tokens": 2000,
                },
            })
            m3 = _write_meta(root, "turn3.json", {
                "exit": 0,
                "status": "OK",
                "conversation_id": sid,
                "model": "gemini-4-neon-high",
                "mode": "accept-edits",
                "duration_seconds": 10.0,
                "num_turns": 7,
                "usage": {
                    "input_tokens": 2500,
                    "cache_read_tokens": 14000,
                    "output_tokens": 500,
                    "total_tokens": 3000,
                },
            })

            orch_stats.cmd_record(str(m1), "agy", resumed=False, db_path=db)
            orch_stats.cmd_record(str(m2), "agy", resumed=True, db_path=db)
            orch_stats.cmd_record(str(m3), "agy", resumed=True, db_path=db)

            conn = sqlite3.connect(str(db))
            rows = conn.execute(
                "SELECT resumed, input_tokens, cache_read_tokens, output_tokens, total_tokens, tokens_is_delta "
                "FROM runs WHERE session_id = ? ORDER BY id ASC",
                (sid,),
            ).fetchall()
            sums = conn.execute(
                "SELECT SUM(input_tokens), SUM(cache_read_tokens), SUM(output_tokens), SUM(total_tokens) "
                "FROM runs WHERE session_id = ?",
                (sid,),
            ).fetchone()
            conn.close()

            self.assertEqual(rows, [
                (0, 1000, 5000, 200, 1200, 1),
                (1, 650, 3200, 150, 800, 1),
                (1, 850, 5800, 150, 1000, 1),
            ])
            self.assertEqual(sums, (2500, 14000, 500, 3000))

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                orch_stats.cmd_summary(limit=10, db_path=db)
            summary_out = buf.getvalue()
            agy_line = next(ln for ln in summary_out.splitlines() if ln.startswith("agy"))
            self.assertIn("2,500", agy_line)
            self.assertIn("14,000", agy_line)
            self.assertIn("500", agy_line)
            self.assertIn("3,000", agy_line)

    def test_legacy_prefix_cumulative_rows_handled_cleanly_on_resume_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "legacy.sqlite"
            sid = "sess-agy-legacy-01"

            # Create legacy 17-column table without tokens_is_delta and insert 2 pre-fix cumulative rows
            conn = sqlite3.connect(str(db))
            conn.execute(
                """
                CREATE TABLE runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    runner TEXT NOT NULL,
                    model TEXT,
                    effort_or_mode TEXT,
                    exit_code INTEGER,
                    status TEXT,
                    session_id TEXT,
                    resumed INTEGER DEFAULT 0,
                    duration_seconds REAL,
                    num_turns INTEGER,
                    input_tokens INTEGER,
                    cache_read_tokens INTEGER,
                    output_tokens INTEGER,
                    total_tokens INTEGER,
                    worktree_used INTEGER DEFAULT 0,
                    cwd TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO runs (
                    ts, runner, model, effort_or_mode, exit_code, status, session_id,
                    resumed, duration_seconds, num_turns, input_tokens, cache_read_tokens,
                    output_tokens, total_tokens, worktree_used, cwd
                ) VALUES
                    (1700000001, 'agy', 'gemini-4-neon-high', 'plan', 0, 'OK', ?, 0, 10.0, 2, 1000, 4000, 200, 1200, 0, '/tmp'),
                    (1700000002, 'agy', 'gemini-4-neon-high', 'plan', 0, 'OK', ?, 1, 10.0, 4, 1500, 7000, 300, 1800, 0, '/tmp')
                """,
                (sid, sid),
            )
            conn.commit()
            conn.close()

            # Turn 3 and Turn 4 arrive after the fix with cumulative totals
            m3 = _write_meta(root, "turn3.json", {
                "exit": 0,
                "status": "OK",
                "conversation_id": sid,
                "model": "gemini-4-neon-high",
                "mode": "plan",
                "duration_seconds": 9.0,
                "usage": {
                    "input_tokens": 2200,
                    "cache_read_tokens": 11000,
                    "output_tokens": 450,
                    "total_tokens": 2650,
                },
            })
            m4 = _write_meta(root, "turn4.json", {
                "exit": 0,
                "status": "OK",
                "conversation_id": sid,
                "model": "gemini-4-neon-high",
                "mode": "plan",
                "duration_seconds": 6.0,
                "usage": {
                    "input_tokens": 2600,
                    "cache_read_tokens": 13500,
                    "output_tokens": 520,
                    "total_tokens": 3120,
                },
            })
            orch_stats.cmd_record(str(m3), "agy", resumed=True, db_path=db)
            orch_stats.cmd_record(str(m4), "agy", resumed=True, db_path=db)

            conn = sqlite3.connect(str(db))
            post_fix_rows = conn.execute(
                "SELECT input_tokens, cache_read_tokens, output_tokens, total_tokens, tokens_is_delta "
                "FROM runs WHERE session_id = ? AND tokens_is_delta = 1 ORDER BY id ASC",
                (sid,),
            ).fetchall()
            conn.close()

            # Turn 3 delta = cum3 - cum2 (legacy MAX), Turn 4 delta = cum4 - (legacy MAX + Turn 3 delta)
            self.assertEqual(post_fix_rows, [
                (700, 4000, 150, 850, 1),
                (400, 2500, 70, 470, 1),
            ])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                orch_stats.cmd_summary(limit=10, db_path=db)
            agy_line = next(ln for ln in buf.getvalue().splitlines() if ln.startswith("agy"))
            self.assertIn("2,600", agy_line)
            self.assertIn("13,500", agy_line)
            self.assertIn("520", agy_line)
            self.assertIn("3,120", agy_line)

    def test_clamps_negative_delta_and_preserves_null_usage_and_isolates_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "edge.sqlite"

            # Session A: turn 1 -> crashed resume (empty usage) -> smaller cumulative (clamped to 0) -> larger resume
            s1_t1 = _write_meta(root, "s1_t1.json", {
                "exit": 0, "conversation_id": "sess-a",
                "usage": {"input_tokens": 1000, "cache_read_tokens": 2000, "output_tokens": 100, "total_tokens": 1100},
            })
            s1_err = _write_meta(root, "s1_err.json", {
                "exit": 1, "conversation_id": "sess-a", "usage": {},
            })
            s1_drop = _write_meta(root, "s1_drop.json", {
                "exit": 0, "conversation_id": "sess-a",
                "usage": {"input_tokens": 800, "cache_read_tokens": 1500, "output_tokens": 50, "total_tokens": 850},
            })
            s1_t4 = _write_meta(root, "s1_t4.json", {
                "exit": 0, "conversation_id": "sess-a",
                "usage": {"input_tokens": 1400, "cache_read_tokens": 3000, "output_tokens": 180, "total_tokens": 1580},
            })
            # Session B: independent session
            s2_t1 = _write_meta(root, "s2_t1.json", {
                "exit": 0, "conversation_id": "sess-b",
                "usage": {"input_tokens": 500, "cache_read_tokens": 1000, "output_tokens": 60, "total_tokens": 560},
            })

            orch_stats.cmd_record(str(s1_t1), "agy", resumed=False, db_path=db)
            orch_stats.cmd_record(str(s2_t1), "agy", resumed=False, db_path=db)
            orch_stats.cmd_record(str(s1_err), "agy", resumed=True, db_path=db)
            orch_stats.cmd_record(str(s1_drop), "agy", resumed=True, db_path=db)
            orch_stats.cmd_record(str(s1_t4), "agy", resumed=True, db_path=db)

            conn = sqlite3.connect(str(db))
            rows_a = conn.execute(
                "SELECT input_tokens, cache_read_tokens, output_tokens, total_tokens "
                "FROM runs WHERE session_id = 'sess-a' ORDER BY id ASC"
            ).fetchall()
            sums_all = conn.execute(
                "SELECT SUM(input_tokens), SUM(cache_read_tokens), SUM(output_tokens), SUM(total_tokens) FROM runs"
            ).fetchone()
            conn.close()

            self.assertEqual(rows_a, [
                (1000, 2000, 100, 1100),
                (None, None, None, None),
                (0, 0, 0, 0),
                (400, 1000, 80, 480),
            ])
            # sess-a final (1400, 3000, 180, 1580) + sess-b (500, 1000, 60, 560)
            self.assertEqual(sums_all, (1900, 4000, 240, 2140))


class TestOrchStatsGptCumulativeDedup(unittest.TestCase):
    def test_gpt_resumed_session_dedups_cumulative_tokens_with_max_and_sums_empty_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "gpt_dedup.sqlite"

            # GPT resumed session 1: cumulative tokens_used only (typical Codex CLI output)
            g1_t1 = _write_meta(root, "g1_t1.json", {
                "exit": 0,
                "session_id": "gpt-sess-01",
                "model": "gpt-6.3-astra",
                "effort": "medium",
                "duration_seconds": 30.0,
                "tokens_used": 12000,
            })
            g1_t2 = _write_meta(root, "g1_t2.json", {
                "exit": 0,
                "session_id": "gpt-sess-01",
                "model": "gpt-6.3-astra",
                "effort": "medium",
                "duration_seconds": 25.0,
                "tokens_used": 27500,
            })
            g1_t3 = _write_meta(root, "g1_t3.json", {
                "exit": 0,
                "session_id": "gpt-sess-01",
                "model": "gpt-6.3-astra",
                "effort": "medium",
                "duration_seconds": 20.0,
                "tokens_used": 41000,
            })

            # GPT resumed session 2: full usage breakdown (cumulative across turns)
            g2_t1 = _write_meta(root, "g2_t1.json", {
                "exit": 0,
                "session_id": "gpt-sess-02",
                "model": "gpt-6.3-astra",
                "effort": "medium",
                "duration_seconds": 15.0,
                "usage": {
                    "input_tokens": 2000,
                    "cache_read_tokens": 6000,
                    "output_tokens": 400,
                    "total_tokens": 2400,
                },
            })
            g2_t2 = _write_meta(root, "g2_t2.json", {
                "exit": 0,
                "session_id": "gpt-sess-02",
                "model": "gpt-6.3-astra",
                "effort": "medium",
                "duration_seconds": 15.0,
                "usage": {
                    "input_tokens": 4500,
                    "cache_read_tokens": 13000,
                    "output_tokens": 900,
                    "total_tokens": 5400,
                },
            })

            # GPT runs with empty/whitespace session_id: must be summed individually, not collapsed
            g_anon_1 = _write_meta(root, "g_anon_1.json", {
                "exit": 0,
                "session_id": "",
                "model": "gpt-6.3-astra",
                "duration_seconds": 10.0,
                "tokens_used": 3000,
            })
            g_anon_2 = _write_meta(root, "g_anon_2.json", {
                "exit": 0,
                "session_id": "   ",
                "model": "gpt-6.3-astra",
                "duration_seconds": 10.0,
                "tokens_used": 4500,
            })

            orch_stats.cmd_record(str(g1_t1), "gpt", resumed=False, db_path=db)
            orch_stats.cmd_record(str(g1_t2), "gpt", resumed=True, db_path=db)
            orch_stats.cmd_record(str(g1_t3), "gpt", resumed=True, db_path=db)
            orch_stats.cmd_record(str(g2_t1), "gpt", resumed=False, db_path=db)
            orch_stats.cmd_record(str(g2_t2), "gpt", resumed=True, db_path=db)
            orch_stats.cmd_record(str(g_anon_1), "gpt", resumed=False, db_path=db)
            orch_stats.cmd_record(str(g_anon_2), "gpt", resumed=False, db_path=db)

            # Verify stored rows have tokens_is_delta = 0
            conn = sqlite3.connect(str(db))
            flags = {r[0] for r in conn.execute("SELECT tokens_is_delta FROM runs WHERE runner = 'gpt'").fetchall()}
            conn.close()
            self.assertEqual(flags, {0})

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                orch_stats.cmd_summary(limit=10, db_path=db)
            gpt_line = next(ln for ln in buf.getvalue().splitlines() if ln.startswith("gpt"))
            cols = gpt_line.split()
            # runner runs sess ok resumed wt min in_tok cache_tok out_tok total_tok
            self.assertEqual(cols[0], "gpt")
            self.assertEqual(cols[1], "7")       # 7 runs
            self.assertEqual(cols[2], "4")       # 2 named sessions + 2 anonymous rows
            self.assertEqual(cols[7], "4,500")   # MAX(2000, 4500)
            self.assertEqual(cols[8], "13,000")  # MAX(6000, 13000)
            self.assertEqual(cols[9], "900")     # MAX(400, 900)
            # 41,000 (sess-01 MAX) + 5,400 (sess-02 MAX) + 3,000 + 4,500 = 53,900
            self.assertEqual(cols[10], "53,900")

    def test_mixed_agy_delta_and_gpt_cumulative_in_same_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "mixed.sqlite"

            # AGY resumed session (tokens_is_delta=1 -> summed deltas)
            a1 = _write_meta(root, "a1.json", {
                "exit": 0, "conversation_id": "agy-s1", "duration_seconds": 10.0,
                "usage": {"input_tokens": 1000, "cache_read_tokens": 3000, "output_tokens": 200, "total_tokens": 1200},
            })
            a2 = _write_meta(root, "a2.json", {
                "exit": 0, "conversation_id": "agy-s1", "duration_seconds": 10.0,
                "usage": {"input_tokens": 1800, "cache_read_tokens": 7000, "output_tokens": 500, "total_tokens": 2300},
            })
            # GPT resumed session (tokens_is_delta=0 -> MAX dedup)
            g1 = _write_meta(root, "g1.json", {
                "exit": 0, "session_id": "gpt-s1", "duration_seconds": 15.0,
                "usage": {"input_tokens": 5000, "cache_read_tokens": 10000, "output_tokens": 800, "total_tokens": 5800},
            })
            g2 = _write_meta(root, "g2.json", {
                "exit": 0, "session_id": "gpt-s1", "duration_seconds": 15.0,
                "usage": {"input_tokens": 9000, "cache_read_tokens": 22000, "output_tokens": 1400, "total_tokens": 10400},
            })

            orch_stats.cmd_record(str(a1), "agy", resumed=False, db_path=db)
            orch_stats.cmd_record(str(a2), "agy", resumed=True, db_path=db)
            orch_stats.cmd_record(str(g1), "gpt", resumed=False, db_path=db)
            orch_stats.cmd_record(str(g2), "gpt", resumed=True, db_path=db)

            # Also verify a gpt row explicitly marked tokens_is_delta=1 is summed (not collapsed into MAX)
            conn = sqlite3.connect(str(db))
            conn.execute(
                """
                INSERT INTO runs (
                    ts, runner, model, effort_or_mode, exit_code, status, session_id,
                    resumed, duration_seconds, num_turns, input_tokens, cache_read_tokens,
                    output_tokens, total_tokens, worktree_used, cwd, tokens_is_delta
                ) VALUES (1700000010, 'gpt', 'gpt-6.3-astra', 'medium', 0, 'OK', 'gpt-s1', 1, 5.0, 1, 1000, 2000, 100, 1100, 0, '/tmp', 1)
                """
            )
            conn.commit()
            conn.close()

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                orch_stats.cmd_summary(limit=10, db_path=db)
            lines = buf.getvalue().splitlines()
            agy_cols = next(ln for ln in lines if ln.startswith("agy")).split()
            gpt_cols = next(ln for ln in lines if ln.startswith("gpt")).split()

            # AGY: delta sum == exact turn-2 cumulative
            self.assertEqual(agy_cols[7:11], ["1,800", "7,000", "500", "2,300"])
            # GPT: MAX(5000,9000)+1000=10000, MAX(10000,22000)+2000=24000, MAX(800,1400)+100=1500, MAX(5800,10400)+1100=11500
            self.assertEqual(gpt_cols[7:11], ["10,000", "24,000", "1,500", "11,500"])


if __name__ == "__main__":
    unittest.main()
