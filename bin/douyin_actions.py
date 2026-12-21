#!/opt/seestars/venv/bin/python
"""
douyin_actions.py — 抖音写操作（点赞/评论等）本地幂等状态机（基于 /var/lib/seestars/state.db）

状态流转规则（对齐 patrol-playbook.md 写操作防重复规范）：
  - PENDING            : 已登记计划，尚未发起写操作，允许 claim -> SENDING
  - SENDING            : 已落盘准备发送或发送中途中断，禁止重发（必须先只读审计）
  - CONFIRMED          : 已确认成功（含 cid / 回执 / 审计查实），禁止重发
  - UNKNOWN_NEED_AUDIT : 结果未知（跳页/超时/监听缺失），严禁直接重试，必须先只读审计
  - FAILED_DEFINITE    : 明确未发出（或只读审计确认远端不存在），在 attempt_count < max_attempts 时允许补发 1 次
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

try:
    import douyin_cdp as cdpmod  # noqa: E402
    DEFAULT_DB = cdpmod.STATE_DB
except Exception:
    cdpmod = None  # type: ignore
    DEFAULT_DB = Path((os.environ.get("SEESTARS_STATE_DIR") or "").strip() or "/var/lib/seestars") / "state.db"

STATUS_PENDING = "PENDING"
STATUS_SENDING = "SENDING"
STATUS_CONFIRMED = "CONFIRMED"
STATUS_FAILED_DEFINITE = "FAILED_DEFINITE"
STATUS_UNKNOWN_NEED_AUDIT = "UNKNOWN_NEED_AUDIT"

VALID_STATUSES = frozenset({
    STATUS_PENDING,
    STATUS_SENDING,
    STATUS_CONFIRMED,
    STATUS_FAILED_DEFINITE,
    STATUS_UNKNOWN_NEED_AUDIT,
})

BLOCK_SEND_STATUSES = frozenset({
    STATUS_SENDING,
    STATUS_CONFIRMED,
    STATUS_UNKNOWN_NEED_AUDIT,
})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS douyin_actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  aweme_id TEXT NOT NULL,
  action_type TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING' CHECK (
    status IN ('PENDING', 'SENDING', 'CONFIRMED', 'FAILED_DEFINITE', 'UNKNOWN_NEED_AUDIT')
  ),
  cid TEXT DEFAULT NULL,
  detail TEXT DEFAULT '',
  attempt_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(task_id, aweme_id, action_type)
);
CREATE INDEX IF NOT EXISTS idx_douyin_actions_status ON douyin_actions(status);
CREATE INDEX IF NOT EXISTS idx_douyin_actions_aweme ON douyin_actions(aweme_id, action_type);
"""


def _connect(db_path: Union[Path, str] = DEFAULT_DB) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 10000")
    return con


def init_schema(db_path: Union[Path, str] = DEFAULT_DB) -> None:
    """Ensure douyin_actions table and indexes exist (idempotent)."""
    with contextlib.closing(_connect(db_path)) as con:
        con.executescript(SCHEMA_SQL)


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def get_action(
    task_id: str,
    aweme_id: str,
    action_type: str,
    db_path: Union[Path, str] = DEFAULT_DB,
) -> Optional[Dict[str, Any]]:
    with contextlib.closing(_connect(db_path)) as con:
        row = con.execute(
            "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
            (task_id, aweme_id, action_type),
        ).fetchone()
    return _row_to_dict(row)


def ensure_pending(
    task_id: str,
    aweme_id: str,
    action_type: str,
    detail: str = "",
    db_path: Union[Path, str] = DEFAULT_DB,
) -> Dict[str, Any]:
    """Register a planned action in PENDING state if not already present."""
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute(
                """
                INSERT OR IGNORE INTO douyin_actions
                  (task_id, aweme_id, action_type, status, detail, attempt_count)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (task_id, aweme_id, action_type, STATUS_PENDING, detail[:500]),
            )
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            con.execute("COMMIT")
            return dict(row)
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def claim(
    task_id: str,
    aweme_id: str,
    action_type: str,
    detail: str = "",
    allow_retry_failed: bool = True,
    max_attempts: int = 2,
    db_path: Union[Path, str] = DEFAULT_DB,
) -> Dict[str, Any]:
    """
    Atomically check whether (task_id, aweme_id, action_type) may be sent, and if so
    transition it to SENDING and increment attempt_count.

    Returns dict with:
      - can_send (bool): False for CONFIRMED / SENDING / UNKNOWN_NEED_AUDIT or exceeded max_attempts
      - status (str): current persisted status after claim check
      - prev_status (Optional[str]): status before this call
      - reason (str): machine-readable explanation
      - attempt_count (int)
      - cid (Optional[str])
    """
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()

            if row is None:
                if max_attempts < 1:
                    con.execute("COMMIT")
                    return {
                        "can_send": False,
                        "status": None,
                        "prev_status": None,
                        "reason": "max_attempts_zero",
                        "attempt_count": 0,
                        "cid": None,
                    }
                con.execute(
                    """
                    INSERT INTO douyin_actions
                      (task_id, aweme_id, action_type, status, detail, attempt_count)
                    VALUES (?, ?, ?, ?, ?, 1)
                    """,
                    (task_id, aweme_id, action_type, STATUS_SENDING, detail[:500]),
                )
                con.execute("COMMIT")
                return {
                    "can_send": True,
                    "status": STATUS_SENDING,
                    "prev_status": None,
                    "reason": "claimed_new",
                    "attempt_count": 1,
                    "cid": None,
                }

            cur_status = row["status"]
            attempts = int(row["attempt_count"])
            cid = row["cid"]

            if cur_status in BLOCK_SEND_STATUSES:
                con.execute("COMMIT")
                return {
                    "can_send": False,
                    "status": cur_status,
                    "prev_status": cur_status,
                    "reason": f"blocked_by_{cur_status}",
                    "attempt_count": attempts,
                    "cid": cid,
                }

            if cur_status == STATUS_FAILED_DEFINITE and not allow_retry_failed:
                con.execute("COMMIT")
                return {
                    "can_send": False,
                    "status": cur_status,
                    "prev_status": cur_status,
                    "reason": "retry_disabled_for_FAILED_DEFINITE",
                    "attempt_count": attempts,
                    "cid": cid,
                }

            if attempts >= max_attempts:
                con.execute("COMMIT")
                return {
                    "can_send": False,
                    "status": cur_status,
                    "prev_status": cur_status,
                    "reason": f"max_attempts_reached:{attempts}/{max_attempts}",
                    "attempt_count": attempts,
                    "cid": cid,
                }

            new_attempts = attempts + 1
            new_detail = detail[:500] if detail else row["detail"]
            con.execute(
                """
                UPDATE douyin_actions
                SET status=?, attempt_count=?, detail=?, updated_at=CURRENT_TIMESTAMP
                WHERE task_id=? AND aweme_id=? AND action_type=?
                """,
                (STATUS_SENDING, new_attempts, new_detail, task_id, aweme_id, action_type),
            )
            con.execute("COMMIT")
            return {
                "can_send": True,
                "status": STATUS_SENDING,
                "prev_status": cur_status,
                "reason": f"claimed_from_{cur_status}",
                "attempt_count": new_attempts,
                "cid": cid,
            }
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def mark(
    task_id: str,
    aweme_id: str,
    action_type: str,
    status: str,
    cid: Optional[str] = None,
    detail: Optional[str] = None,
    upsert: bool = True,
    db_path: Union[Path, str] = DEFAULT_DB,
) -> Dict[str, Any]:
    """Update persisted status (and optional cid/detail) for an action."""
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {sorted(VALID_STATUSES)}")

    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            if row is None:
                if not upsert:
                    raise KeyError(f"Action not found: ({task_id}, {aweme_id}, {action_type})")
                con.execute(
                    """
                    INSERT INTO douyin_actions
                      (task_id, aweme_id, action_type, status, cid, detail, attempt_count)
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (task_id, aweme_id, action_type, status, cid, (detail or "")[:500]),
                )
            else:
                new_cid = cid if cid is not None else row["cid"]
                new_detail = detail[:500] if detail is not None else row["detail"]
                con.execute(
                    """
                    UPDATE douyin_actions
                    SET status=?, cid=?, detail=?, updated_at=CURRENT_TIMESTAMP
                    WHERE task_id=? AND aweme_id=? AND action_type=?
                    """,
                    (status, new_cid, new_detail, task_id, aweme_id, action_type),
                )
            updated = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            con.execute("COMMIT")
            return dict(updated)
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def release_for_retry_after_audit(
    task_id: str,
    aweme_id: str,
    action_type: str,
    audit_detail: str = "audit_confirmed_absent",
    db_path: Union[Path, str] = DEFAULT_DB,
) -> Dict[str, Any]:
    """
    Transition SENDING or UNKNOWN_NEED_AUDIT -> FAILED_DEFINITE ONLY after a read-only
    remote audit confirmed the action was not applied on Douyin.
    """
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            if row is None:
                raise KeyError(f"Action not found: ({task_id}, {aweme_id}, {action_type})")
            if row["status"] not in (STATUS_SENDING, STATUS_UNKNOWN_NEED_AUDIT):
                raise RuntimeError(
                    f"Cannot release status={row['status']} for retry; expected SENDING or UNKNOWN_NEED_AUDIT"
                )
            con.execute(
                """
                UPDATE douyin_actions
                SET status=?, detail=?, updated_at=CURRENT_TIMESTAMP
                WHERE task_id=? AND aweme_id=? AND action_type=?
                """,
                (STATUS_FAILED_DEFINITE, audit_detail[:500], task_id, aweme_id, action_type),
            )
            updated = con.execute(
                "SELECT * FROM douyin_actions WHERE task_id=? AND aweme_id=? AND action_type=?",
                (task_id, aweme_id, action_type),
            ).fetchone()
            con.execute("COMMIT")
            return dict(updated)
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


def list_task(task_id: str, db_path: Union[Path, str] = DEFAULT_DB) -> List[Dict[str, Any]]:
    with contextlib.closing(_connect(db_path)) as con:
        rows = con.execute(
            "SELECT * FROM douyin_actions WHERE task_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_task(task_id: str, db_path: Union[Path, str] = DEFAULT_DB) -> int:
    with contextlib.closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            cur = con.execute("DELETE FROM douyin_actions WHERE task_id=?", (task_id,))
            con.execute("COMMIT")
            return cur.rowcount
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise


@dataclass(frozen=True)
class ActionHandle:
    """Convenience bound handle providing handle.claim() and handle.mark(status, cid=None)."""

    task_id: str
    aweme_id: str
    action_type: str
    db_path: Union[Path, str] = DEFAULT_DB

    def get(self) -> Optional[Dict[str, Any]]:
        return get_action(self.task_id, self.aweme_id, self.action_type, db_path=self.db_path)

    def claim(self, detail: str = "", allow_retry_failed: bool = True, max_attempts: int = 2) -> Dict[str, Any]:
        return claim(
            self.task_id,
            self.aweme_id,
            self.action_type,
            detail=detail,
            allow_retry_failed=allow_retry_failed,
            max_attempts=max_attempts,
            db_path=self.db_path,
        )

    def mark(self, status: str, cid: Optional[str] = None, detail: Optional[str] = None) -> Dict[str, Any]:
        return mark(
            self.task_id,
            self.aweme_id,
            self.action_type,
            status=status,
            cid=cid,
            detail=detail,
            db_path=self.db_path,
        )


def run_self_test(db_path: Union[Path, str] = DEFAULT_DB) -> Dict[str, Any]:
    """Run non-destructive self-test using an isolated temporary task_id, then clean up."""
    init_schema(db_path)
    tid = f"__selftest_{uuid.uuid4().hex[:12]}"
    checks: List[str] = []
    try:
        # 1. New claim -> can_send=True, status=SENDING, attempt=1
        r1 = claim(tid, "aweme_1", "comment", detail="initial attempt", db_path=db_path)
        assert r1["can_send"] is True and r1["status"] == STATUS_SENDING and r1["attempt_count"] == 1
        checks.append("new_claim_ok")

        # 2. Re-claim while SENDING -> blocked
        r2 = claim(tid, "aweme_1", "comment", db_path=db_path)
        assert r2["can_send"] is False and r2["reason"] == "blocked_by_SENDING" and r2["attempt_count"] == 1
        checks.append("block_sending_ok")

        # 3. Mark CONFIRMED with cid -> re-claim blocked & cid preserved
        m1 = mark(tid, "aweme_1", "comment", STATUS_CONFIRMED, cid="772100000001", detail="http200", db_path=db_path)
        assert m1["status"] == STATUS_CONFIRMED and m1["cid"] == "772100000001"
        r3 = claim(tid, "aweme_1", "comment", db_path=db_path)
        assert r3["can_send"] is False and r3["reason"] == "blocked_by_CONFIRMED" and r3["cid"] == "772100000001"
        checks.append("block_confirmed_ok")

        # 4. UNKNOWN_NEED_AUDIT -> blocked until explicit audit release, then max 1 retry (total 2)
        h = ActionHandle(tid, "aweme_2", "comment", db_path=db_path)
        assert h.claim(detail="try1")["can_send"] is True
        h.mark(STATUS_UNKNOWN_NEED_AUDIT, detail="page_drifted")
        r_unk = h.claim()
        assert r_unk["can_send"] is False and r_unk["reason"] == "blocked_by_UNKNOWN_NEED_AUDIT"
        checks.append("block_unknown_ok")

        rel = release_for_retry_after_audit(tid, "aweme_2", "comment", "verified_absent", db_path=db_path)
        assert rel["status"] == STATUS_FAILED_DEFINITE
        r_retry = h.claim(detail="try2", max_attempts=2)
        assert r_retry["can_send"] is True and r_retry["attempt_count"] == 2
        h.mark(STATUS_FAILED_DEFINITE, detail="err_again")
        r_third = h.claim(detail="try3", max_attempts=2)
        assert r_third["can_send"] is False and r_third["reason"].startswith("max_attempts_reached:2/2")
        checks.append("audit_release_and_max2_ok")

        # 5. Direct mark upsert (e.g. remote already liked -> mark CONFIRMED without sending)
        m_like = mark(tid, "aweme_3", "like", STATUS_CONFIRMED, detail="already_liked_remote", db_path=db_path)
        assert m_like["status"] == STATUS_CONFIRMED and m_like["attempt_count"] == 0
        assert claim(tid, "aweme_3", "like", db_path=db_path)["can_send"] is False
        checks.append("direct_confirm_upsert_ok")

        # 6. Pending -> claim
        p_row = ensure_pending(tid, "aweme_4", "like", detail="planned", db_path=db_path)
        assert p_row["status"] == STATUS_PENDING and p_row["attempt_count"] == 0
        r_p = claim(tid, "aweme_4", "like", db_path=db_path)
        assert r_p["can_send"] is True and r_p["prev_status"] == STATUS_PENDING and r_p["attempt_count"] == 1
        checks.append("pending_to_sending_ok")

        # 7. Invalid status rejected + UNIQUE constraint enforced
        invalid_rejected = False
        try:
            mark(tid, "aweme_4", "like", "BOGUS_STATUS", db_path=db_path)
        except ValueError:
            invalid_rejected = True
        assert invalid_rejected
        unique_enforced = False
        with contextlib.closing(_connect(db_path)) as con:
            try:
                con.execute(
                    "INSERT INTO douyin_actions(task_id, aweme_id, action_type, status) VALUES(?,?,?,?)",
                    (tid, "aweme_1", "comment", STATUS_PENDING),
                )
            except sqlite3.IntegrityError:
                unique_enforced = True
        assert unique_enforced
        checks.append("constraints_ok")

        listed = list_task(tid, db_path=db_path)
        assert len(listed) == 4
        checks.append("list_task_ok")
    finally:
        deleted = delete_task(tid, db_path=db_path)

    remaining = list_task(tid, db_path=db_path)
    assert len(remaining) == 0
    return {
        "ok": True,
        "db_path": str(db_path),
        "test_task_id": tid,
        "passed_checks": checks,
        "deleted_test_rows": deleted,
        "remaining_test_rows": len(remaining),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Douyin action idempotency ledger helper")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite DB path")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Ensure douyin_actions schema exists")
    sub.add_parser("self-test", help="Run self-test with temporary task_id and clean up")
    p_list = sub.add_parser("list", help="List rows for a task_id")
    p_list.add_argument("task_id")

    args = parser.parse_args()
    db_path = Path(args.db)
    if args.cmd == "init":
        init_schema(db_path)
        print(json.dumps({"ok": True, "db": str(db_path)}))
    elif args.cmd == "self-test":
        res = run_self_test(db_path)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "list":
        print(json.dumps(list_task(args.task_id, db_path), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
