"""本库流水（change_log）回收。

设计要点（对应硬规则）：

- 开工时指定 ``keep_recent``（0..64）：保留开工时点最近 N 条**已提交**流水；
  开工后写入的流水 seq 更大，天然落在回收窗口之外，全部保留。
- 每个回收作业（recycle job）有持久化回收号 ``RCV-xxxxxx``，进度游标随每步
  事务提交；单步失败整步回滚，作业与进度保持在该步开始前，重启后凭原号继续。
- 受理（start）与每次推进（advance）逐行访问 change_log 最多 64 条：
  每条被回收的流水依次经历 逐行读取(1) + 逐行复制归档(1) + 逐行删除(1) = 3 次
  访问，故每步最多取 21 条（21*3=63 <= 64）；受理只取 MIN/MAX 索引行，不逐行
  扫描，逐行访问计 0。响应返回实访问条数与进度。
- 删除走普通 DELETE，页进入 SQLite freelist，供本库后续写入复用（不 VACUUM、
  不改页大小）。删除前逐行复制到 ``change_log_archive`` 留档。
- 回收只动 change_log / change_log_archive / recycle_jobs 与 meta 中的
  ``user_version_floor``：不写 global_version，不抬人工改动版本——
  ``user_version = max(user_version_floor, MAX(seq WHERE origin='user'))``，
  floor 在开工事务内抬到开工时的最新 user seq，旧 user 流水删尽也不下降。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .config import KEEP_RECENT_MAX, STEP_ACCESS_BUDGET, settings
from .db import Database, now_iso

# 每条回收行：读 1 + 复制 1 + 删除 1 = 3 次逐行访问；21 行 => 63 <= 64
ACCESS_PER_ROW = 3
ROWS_PER_STEP = STEP_ACCESS_BUDGET // ACCESS_PER_ROW  # 21

ARCHIVE_COLS = (
    "seq",
    "product_id",
    "action",
    "origin",
    "order_id",
    "from_price_cents",
    "to_price_cents",
    "from_status",
    "to_status",
    "product_version",
    "created_at",
)


class RecycleError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = extra or {}


def _page_stats(conn: sqlite3.Connection) -> dict[str, int]:
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    return {"page_count": page_count, "freelist_pages": freelist, "reusable_pages": freelist}


def _job_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    done = int(d["rows_deleted"])
    eligible = int(d["eligible_count"])
    d["job_id"] = d["job_id"]
    d["id"] = d["job_id"]
    d["role"] = settings.role
    d["side"] = settings.role
    d["running"] = d["status"] == "running"
    d["completed"] = d["status"] == "completed"
    d["progress_pct"] = round(100.0 * done / eligible, 2) if eligible else 100.0
    d["rows_remaining"] = max(0, eligible - done)
    d["rows_per_step"] = ROWS_PER_STEP
    d["accesses_per_row"] = ACCESS_PER_ROW
    d["step_access_budget"] = STEP_ACCESS_BUDGET
    d["keep_recent_max"] = KEEP_RECENT_MAX
    d["page_stats"] = _page_stats(conn)
    log_total = conn.execute("SELECT COUNT(*) c FROM change_log").fetchone()["c"]
    arc_total = conn.execute("SELECT COUNT(*) c FROM change_log_archive").fetchone()["c"]
    d["change_log_rows_now"] = int(log_total)
    d["archived_rows_now"] = int(arc_total)
    return d


def _load_job_row(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM recycle_jobs WHERE job_id=?", (job_id,)).fetchone()


def get_job(db: Database, job_id: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        row = _load_job_row(conn, job_id)
        if row is None:
            raise RecycleError("recycle_job_not_found", f"回收作业不存在：{job_id}", status_code=404)
        return _job_to_dict(conn, row)


def list_jobs(db: Database, limit: int = 50) -> dict[str, Any]:
    with db.read_tx() as conn:
        rows = conn.execute(
            "SELECT * FROM recycle_jobs ORDER BY seq DESC LIMIT ?", (int(limit),)
        ).fetchall()
        running = conn.execute(
            "SELECT job_id FROM recycle_jobs WHERE status='running' ORDER BY seq"
        ).fetchall()
        jobs = [_job_to_dict(conn, r) for r in rows]
    return {
        "role": settings.role,
        "jobs": jobs,
        "running_job_ids": [r["job_id"] for r in running],
        "count": len(jobs),
    }


def arm_fail_next_step(db: Database) -> dict[str, Any]:
    """武装“下一次推进失败一次”：开关在独立事务清除/置位，推进失败回滚不会复活它。"""
    with db.tx() as conn:
        Database.set_meta(conn, "recycle_fail_next_step", "1")
    return {"ok": True, "armed": True, "role": settings.role, "message": "下一次 /recycle/jobs/{id}/advance 将在该步提交前失败一次"}


def _is_fail_armed_and_clear(db: Database) -> bool:
    with db.tx() as conn:
        armed = Database.get_meta(conn, "recycle_fail_next_step", "0") == "1"
        if armed:
            Database.set_meta(conn, "recycle_fail_next_step", "0")
        return armed


def start_job(db: Database, keep_recent: int) -> dict[str, Any]:
    """受理一个本库回收作业。

    冻结回收窗口（seq <= 开工最大 seq - keep_recent），并在同一事务内把
    user_version_floor 抬到当前人工改动版本；不触碰 global_version。
    """
    if not isinstance(keep_recent, int) or isinstance(keep_recent, bool):
        raise RecycleError("bad_keep_recent", "keep_recent 必须是 0..64 的整数")
    if keep_recent < 0 or keep_recent > KEEP_RECENT_MAX:
        raise RecycleError("bad_keep_recent", f"keep_recent 必须在 0..{KEEP_RECENT_MAX} 之间，收到 {keep_recent}")

    with db.tx() as conn:
        running = conn.execute("SELECT job_id FROM recycle_jobs WHERE status='running'").fetchall()
        if running:
            raise RecycleError(
                "recycle_job_already_running",
                f"本库已有进行中的回收作业 {running[0]['job_id']}，请先推进完成或凭原回收号继续",
                status_code=409,
                extra={"running_job_id": running[0]["job_id"]},
            )

        bounds = conn.execute(
            "SELECT COALESCE(MIN(seq),0) AS mn, COALESCE(MAX(seq),0) AS mx, COUNT(*) AS c "
            "FROM change_log"
        ).fetchone()
        min_seq, max_seq, log_count = int(bounds["mn"]), int(bounds["mx"]), int(bounds["c"])
        cutoff = max_seq - keep_recent
        # seq 连续（每条已提交写事务分配 global_version+1），窗口行数直接可得，无需逐行扫描
        eligible = max(0, cutoff - min_seq + 1) if log_count and cutoff >= min_seq else 0

        seq_row = conn.execute("SELECT COALESCE(MAX(seq),0)+1 AS s FROM recycle_jobs").fetchone()
        job_seq = int(seq_row["s"])
        job_id = f"RCV-{job_seq:06d}"
        ts = now_iso()

        # 关键：抬人工改动版本栅栏，保证随后删除旧 user 流水时 user_version 不下降
        current_user_version = Database.user_version(conn)
        old_floor = int(Database.get_meta(conn, "user_version_floor", "0") or 0)
        if current_user_version > old_floor:
            Database.set_meta(conn, "user_version_floor", current_user_version)
        # 明确不写 global_version：回收不得改变全局版本
        gv_before = Database.global_version(conn)

        conn.execute(
            "INSERT INTO recycle_jobs(job_id, seq, keep_recent, min_seq, max_seq_at_start, cutoff_seq, "
            "cursor_seq, eligible_count, status, note, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?, 'running', ?, ?, ?)",
            (
                job_id, job_seq, keep_recent, min_seq, max_seq, cutoff, min_seq, eligible,
                (f"保留开工时点最近 {keep_recent} 条已提交流水，仅回收 seq<={cutoff} 的旧流水；"
                 "开工后写入的流水全部保留"),
                ts, ts,
            ),
        )
        row = _load_job_row(conn, job_id)
        result = _job_to_dict(conn, row)
        gv_before = Database.global_version(conn)

    result["accept_accesses"] = 0  # 受理仅 MIN/MAX 索引读，不做逐行访问
    with db.read_tx() as conn:
        result["global_version_unchanged"] = Database.global_version(conn) == gv_before
        result["versions"] = {
            "global_version": Database.global_version(conn),
            "user_version": Database.user_version(conn),
            "user_version_floor": int(Database.get_meta(conn, "user_version_floor", "0") or 0),
        }
    result["message"] = (
        f"回收作业 {job_id} 已受理：冻结窗口 {eligible} 条（保留最近 {keep_recent} 条），"
        f"每次推进最多逐行访问 {STEP_ACCESS_BUDGET} 条（本步上限 {ROWS_PER_STEP} 行 × 3）"
    )
    return result


def advance_job(db: Database, job_id: str) -> dict[str, Any]:
    """推进一个回收步：单事务内 读->归档->删除 至多 ROWS_PER_STEP 行。

    任一步失败整体回滚：作业进度与流水都保持在该步开始前，可凭原回收号重试。
    """
    with db.read_tx() as conn:
        row = _load_job_row(conn, job_id)
        if row is None:
            raise RecycleError("recycle_job_not_found", f"回收作业不存在：{job_id}", status_code=404)
        if row["status"] != "running":
            raise RecycleError(
                "recycle_job_not_running",
                f"回收作业 {job_id} 已完成，无需继续推进",
                status_code=409,
                extra={"job": _job_to_dict(conn, row)},
            )
        before = _job_to_dict(conn, row)

    fail_armed = _is_fail_armed_and_clear(db)

    step_read = step_copied = step_deleted = 0
    try:
        with db.tx() as conn:
            job = _load_job_row(conn, job_id)
            if job is None:
                raise RecycleError("recycle_job_not_found", f"回收作业不存在：{job_id}", status_code=404)
            cursor = int(job["cursor_seq"])
            cutoff = int(job["cutoff_seq"])
            ts = now_iso()

            # 逐行读取（1/3）：严格按 seq 游标，最多 ROWS_PER_STEP 行；窗口在开工时冻结，
            # 开工后新写入的 seq > cutoff，永远不会被本语句选中。
            rows = conn.execute(
                "SELECT * FROM change_log WHERE seq >= ? AND seq <= ? ORDER BY seq ASC LIMIT ?",
                (cursor, cutoff, ROWS_PER_STEP),
            ).fetchall()
            step_read = len(rows)

            for r in rows:
                # 逐行复制归档（2/3）
                conn.execute(
                    "INSERT INTO change_log_archive(seq, product_id, action, origin, order_id, "
                    "from_price_cents, to_price_cents, from_status, to_status, product_version, "
                    "created_at, job_id, archived_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*(r[c] for c in ARCHIVE_COLS), job_id, ts),
                )
                # 逐行删除（3/3）：页进 freelist，供本库后续写入复用
                conn.execute("DELETE FROM change_log WHERE seq=?", (r["seq"],))
                step_copied += 1
                step_deleted += 1

            new_cursor = cursor + step_read
            new_status = "running"
            completed_at = None
            if new_cursor > cutoff or step_read == 0:
                new_status = "completed"
                completed_at = ts

            conn.execute(
                "UPDATE recycle_jobs SET cursor_seq=?, status=?, step_count=step_count+1, "
                "rows_read=rows_read+?, rows_copied=rows_copied+?, rows_deleted=rows_deleted+?, "
                "total_accesses=total_accesses+?, updated_at=?, completed_at=COALESCE(completed_at,?) "
                "WHERE job_id=?",
                (
                    new_cursor, new_status, step_read, step_copied, step_deleted,
                    step_read * ACCESS_PER_ROW, ts, completed_at, job_id,
                ),
            )

            if fail_armed:
                # 故障演练：在提交点前抛错，整步回滚（故障开关已在独立事务清掉，不会复活）
                raise RuntimeError("simulated recycle step failure (drill_recycle_fail_next_step)")

            refreshed = _load_job_row(conn, job_id)
            tx_view = _job_to_dict(conn, refreshed)
            gv = Database.global_version(conn)
            uv = Database.user_version(conn)
    except RecycleError:
        raise
    except Exception as exc:
        raise RecycleError(
            "recycle_step_failed",
            f"回收步失败，已回滚到该步开始前的流水与进度，可凭回收号 {job_id} 重新推进：{exc}",
            status_code=500,
            extra={"job_id": job_id, "rolled_back": True, "resume_with": f"POST /recycle/jobs/{job_id}/advance"},
        ) from exc

    step_accesses = step_read * ACCESS_PER_ROW
    tx_view["step"] = {
        "rows_read": step_read,
        "rows_copied": step_copied,
        "rows_deleted": step_deleted,
        "accesses": step_accesses,
        "access_breakdown": {"read": step_read, "copy": step_copied, "delete": step_deleted},
        "within_step_budget": step_accesses <= STEP_ACCESS_BUDGET,
        "step_budget": STEP_ACCESS_BUDGET,
        "simulated_failure_armed": fail_armed,
    }
    tx_view["versions"] = {"global_version": gv, "user_version": uv}
    tx_view["message"] = (
        f"回收步完成：实访问 {step_accesses} 条（读{step_read}/复制{step_copied}/删{step_deleted}），"
        + ("作业已全部回收完成" if tx_view["completed"] else f"剩余 {tx_view['rows_remaining']} 条，可继续推进")
    )
    tx_view["before_step"] = {"cursor_seq": before["cursor_seq"], "status": before["status"]}
    return tx_view


def archive_list(db: Database, limit: int = 100, seq_from: int | None = None, seq_to: int | None = None) -> dict[str, Any]:
    with db.read_tx() as conn:
        sql = "SELECT * FROM change_log_archive WHERE 1=1"
        params: list[Any] = []
        if seq_from is not None:
            sql += " AND seq >= ?"
            params.append(int(seq_from))
        if seq_to is not None:
            sql += " AND seq <= ?"
            params.append(int(seq_to))
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
        total = conn.execute("SELECT COUNT(*) c FROM change_log_archive").fetchone()["c"]
    return {"role": settings.role, "entries": [dict(r) for r in rows], "count": len(rows), "archive_total": int(total)}


def checkpoint(db: Database) -> dict[str, Any]:
    """合并 WAL，便于观测 freelist 页被后续写入复用（运维用，不计入回收逐行预算）。"""
    conn = db.connect()
    try:
        before = {
            "page_count": int(conn.execute("PRAGMA page_count").fetchone()[0] or 0),
            "freelist_pages": int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0),
        }
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        after = {
            "page_count": int(conn.execute("PRAGMA page_count").fetchone()[0] or 0),
            "freelist_pages": int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0),
        }
    finally:
        conn.close()
    return {"ok": True, "role": settings.role, "before": before, "after": after, "message": "WAL 已合并；freelist 页可供本库后续写入复用"}
