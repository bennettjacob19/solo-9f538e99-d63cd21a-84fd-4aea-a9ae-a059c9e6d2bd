"""Side-local operations: product reads, user mutations, idempotent repair commits."""
from __future__ import annotations

import sqlite3
import threading
from typing import Any

from . import digests
from .config import settings
from .db import Database, now_iso
from .utils import product_to_dict, to_price_cents, validate_product_id

# 最近一次写操作的行数统计（进程内；响应体始终带回精确值）
_stats_lock = threading.Lock()
LAST_WRITE_STATS: dict[str, Any] = {}
MAX_DIGEST_WRITES_OBSERVED = 0


def _bump_stats(stats: dict[str, Any]) -> None:
    global MAX_DIGEST_WRITES_OBSERVED
    with _stats_lock:
        LAST_WRITE_STATS.clear()
        LAST_WRITE_STATS.update(stats)
        if stats.get("digest_writes", 0) > MAX_DIGEST_WRITES_OBSERVED:
            MAX_DIGEST_WRITES_OBSERVED = stats["digest_writes"]


def get_product_row(conn: sqlite3.Connection, product_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()


def actual_product(db: Database, product_id: int) -> dict[str, Any]:
    validate_product_id(product_id)
    with db.read_tx() as conn:
        row = get_product_row(conn, product_id)
        result = product_to_dict(row, side=settings.role)
        gv = Database.global_version(conn)
        uv = Database.user_version(conn)
        digest = digests.product_digest(conn, product_id)
    result["global_version"] = gv
    result["user_version"] = uv
    result["digest_hash"] = digest["hash"]
    result["digest_found"] = digest["found"]
    return result


def products_batch(db: Database, ids: list[int]) -> dict[str, Any]:
    clean_ids: list[int] = []
    for i in ids:
        try:
            i = int(i)
        except (TypeError, ValueError):
            continue
        if 1 <= i <= 4096 and i not in clean_ids:
            clean_ids.append(i)
    out: dict[str, dict[str, Any]] = {}
    with db.read_tx() as conn:
        for pid in clean_ids:
            out[str(pid)] = product_to_dict(get_product_row(conn, pid), side=settings.role)
    return {"side": settings.role, "items": out, "ids": clean_ids}


def apply_user_mutation(
    db: Database,
    product_id: int,
    action: str,
    *,
    price: Any = None,
    price_cents: int | None = None,
    origin: str = "user",
    order_id: str | None = None,
) -> dict[str, Any]:
    """改价 / 下架 / 上架的无条件本地写入。单事务，摘要最多 4 条写。"""
    validate_product_id(product_id)
    if action not in ("price", "delist", "relist"):
        raise ValueError(f"unsupported action: {action}")

    if price_cents is None and price is not None:
        price_cents = to_price_cents(price)
    if action == "price" and price_cents is None:
        raise ValueError("price is required for price change")

    writes = {"meta": 0, "change_log": 0, "products": 0, "digest": 0, "repair_applies": 0}
    with db.tx() as conn:
        seq = Database.global_version(conn) + 1
        Database.set_meta(conn, "global_version", seq)
        writes["meta"] += 1

        row = get_product_row(conn, product_id)
        ts = now_iso()
        old_price = row["price_cents"] if row else None
        old_status = row["status"] if row else None
        old_ver = int(row["version"]) if row else 0

        if row is None:
            new_ver = 1
            if action == "delist":
                new_status = "delisted"
                new_price = price_cents  # 可能为 None
            elif action == "relist":
                new_status = "on_sale"
                new_price = None
            else:
                new_status = "on_sale"
                new_price = price_cents
            conn.execute(
                "INSERT INTO products(id, price_cents, status, version, updated_seq, updated_at, origin, order_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (product_id, new_price, new_status, new_ver, seq, ts, origin, order_id),
            )
        else:
            new_ver = old_ver + 1
            new_status = old_status
            new_price = old_price
            if action == "price":
                new_price = price_cents
            elif action == "delist":
                new_status = "delisted"
                if price_cents is not None:
                    new_price = price_cents
            elif action == "relist":
                new_status = "on_sale"
            conn.execute(
                "UPDATE products SET price_cents=?, status=?, version=?, updated_seq=?, updated_at=?, "
                "origin=?, order_id=? WHERE id=?",
                (new_price, new_status, new_ver, seq, ts, origin, order_id, product_id),
            )
        writes["products"] += 1

        conn.execute(
            "INSERT INTO change_log(seq, product_id, action, origin, order_id, "
            "from_price_cents, to_price_cents, from_status, to_status, product_version, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                seq,
                product_id,
                action,
                origin,
                order_id,
                old_price,
                new_price,
                old_status,
                new_status,
                new_ver,
                ts,
            ),
        )
        writes["change_log"] += 1

        writes["digest"] += digests.rebuild_path(conn, product_id, seq)
        row2 = get_product_row(conn, product_id)
        result = product_to_dict(row2, side=settings.role)
        result["global_version"] = seq
        result["user_version"] = Database.user_version(conn)

    total = sum(writes.values())
    stats = {
        "role": settings.role,
        "product_id": product_id,
        "action": action,
        "writes_by_table": writes,
        "digest_writes": writes["digest"],
        "row_writes": total,
        "write_count": total,
        "digest_write_limit": 16,
        "within_digest_limit": writes["digest"] <= 16,
        "within_total_limit": total <= 16,
        "at": now_iso(),
    }
    result["write_stats"] = stats
    result["digest_writes"] = writes["digest"]
    result["rows_written"] = total
    result["write_count"] = total
    _bump_stats(stats)
    return result


def commit_repair_item(db: Database, order_id: str, item: dict[str, Any]) -> dict[str, Any]:
    """按原单对单个商品做幂等补写。

    - (order_id, product_id) 已在 repair_applies：直接返回 already_applied，绝不再写；
    - 否则按发单时钉住的 store_version / 存在性做条件写；
      若该商品在发单后被改过（版本不符 / 已出现 / 已消失），返回 conflict，不覆盖后改的价格。
    """
    product_id = int(item["product_id"])
    validate_product_id(product_id)
    pinned_exists = bool(item.get("store_exists"))
    pinned_version = int(item.get("store_version") or 0)
    target_exists = bool(item.get("target_exists", 1))
    target_status = item.get("target_status") or "on_sale"
    target_cents = item.get("target_price_cents")

    with db.tx() as conn:
        ledger = conn.execute(
            "SELECT * FROM repair_applies WHERE order_id=? AND product_id=?",
            (order_id, product_id),
        ).fetchone()
        if ledger is not None:
            row = get_product_row(conn, product_id)
            actual = product_to_dict(row, side=settings.role)
            return {
                "product_id": product_id,
                "outcome": "already_applied",
                "committed": True,
                "write_performed": False,
                "ledger_version": int(ledger["product_version"]),
                "actual": actual,
            }

        row = get_product_row(conn, product_id)
        # 乐观条件：必须仍是发单时看到的那个版本/存在状态
        if pinned_exists:
            if row is None or int(row["version"]) != pinned_version:
                actual = product_to_dict(row, side=settings.role)
                return {
                    "product_id": product_id,
                    "outcome": "conflict",
                    "committed": False,
                    "write_performed": False,
                    "reason": "store_product_changed_after_issue",
                    "pinned_version": pinned_version,
                    "actual": actual,
                }
        else:
            if row is not None:
                return {
                    "product_id": product_id,
                    "outcome": "conflict",
                    "committed": False,
                    "write_performed": False,
                    "reason": "store_product_appeared_after_issue",
                    "pinned_version": 0,
                    "actual": product_to_dict(row, side=settings.role),
                }

        seq = Database.global_version(conn) + 1
        Database.set_meta(conn, "global_version", seq)
        ts = now_iso()

        if not target_exists:
            if row is not None:
                old_ver = int(row["version"])
                conn.execute("DELETE FROM products WHERE id=?", (product_id,))
            else:
                old_ver = 0
            new_version = pinned_version + 1 if pinned_exists else 1
            action = "repair_delete"
            new_cents = None
            new_status = "absent"
        else:
            new_version = pinned_version + 1 if pinned_exists else 1
            if row is None:
                conn.execute(
                    "INSERT INTO products(id, price_cents, status, version, updated_seq, updated_at, origin, order_id) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (product_id, target_cents, target_status, new_version, seq, ts, "repair", order_id),
                )
            else:
                conn.execute(
                    "UPDATE products SET price_cents=?, status=?, version=?, updated_seq=?, updated_at=?, "
                    "origin='repair', order_id=? WHERE id=?",
                    (target_cents, target_status, new_version, seq, ts, order_id, product_id),
                )
            action = "repair_put"
            new_cents = target_cents
            new_status = target_status

        conn.execute(
            "INSERT INTO change_log(seq, product_id, action, origin, order_id, "
            "from_price_cents, to_price_cents, from_status, to_status, product_version, created_at) "
            "VALUES(?,?,?,?, 'repair', ?,?,?,?,?,?)",
            (
                seq,
                product_id,
                action,
                order_id,
                row["price_cents"] if row else None,
                new_cents,
                row["status"] if row else None,
                None if not target_exists else new_status,
                new_version,
                ts,
            ),
        )
        digest_writes = digests.rebuild_path(conn, product_id, seq)
        conn.execute(
            "INSERT INTO repair_applies(order_id, product_id, status, outcome, price_cents, pstatus, "
            "product_version, created_at) VALUES(?,?, 'committed','applied',?,?,?,?)",
            (order_id, product_id, new_cents, new_status if target_exists else None, new_version, ts),
        )
        actual = actual_product(db, product_id) if False else product_to_dict(
            get_product_row(conn, product_id), side=settings.role
        )
        actual["global_version"] = seq
        return {
            "product_id": product_id,
            "outcome": "applied",
            "committed": True,
            "write_performed": True,
            "new_version": new_version,
            "digest_writes": digest_writes,
            "actual": actual,
        }


def repair_apply_batch(db: Database, order_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    results = []
    applied = already = conflicts = 0
    for item in items:
        try:
            r = commit_repair_item(db, order_id, item)
        except ValueError as exc:
            r = {"product_id": item.get("product_id"), "outcome": "error", "committed": False, "error": str(exc)}
        results.append(r)
        if r["outcome"] == "applied":
            applied += 1
        elif r["outcome"] == "already_applied":
            already += 1
        elif r["outcome"] == "conflict":
            conflicts += 1
    return {
        "side": settings.role,
        "order_id": order_id,
        "results": results,
        "applied": applied,
        "already_applied": already,
        "conflicts": conflicts,
        "write_performed_count": applied,
    }


def repair_ledger(db: Database, order_id: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        rows = conn.execute(
            "SELECT * FROM repair_applies WHERE order_id=? ORDER BY product_id", (order_id,)
        ).fetchall()
    entries = [dict(r) for r in rows]
    return {
        "side": settings.role,
        "order_id": order_id,
        "entries": entries,
        "count": len(entries),
        "by_product": {str(e["product_id"]): e for e in entries},
    }


def freshness(db: Database, since_user_seq: int) -> dict[str, Any]:
    vers = db.versions()
    current_user = vers["user_version"]
    return {
        "side": settings.role,
        "since_user_seq": int(since_user_seq or 0),
        "current_user_seq": current_user,
        "changed": current_user > int(since_user_seq or 0),
        **vers,
    }


def stats(db: Database) -> dict[str, Any]:
    with db.read_tx() as conn:
        products = conn.execute("SELECT COUNT(*) c FROM products").fetchone()["c"]
        digests_n = conn.execute("SELECT COUNT(*) c FROM digest_nodes").fetchone()["c"]
        repairs = conn.execute("SELECT COUNT(*) c FROM repair_applies").fetchone()["c"]
        orders_n = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
        change_log_n = conn.execute("SELECT COUNT(*) c FROM change_log").fetchone()["c"]
        archive_n = conn.execute("SELECT COUNT(*) c FROM change_log_archive").fetchone()["c"]
        jobs_n = conn.execute("SELECT COUNT(*) c FROM recycle_jobs").fetchone()["c"]
        running = conn.execute(
            "SELECT * FROM recycle_jobs WHERE status='running' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
        freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        vers = {
            "global_version": Database.global_version(conn),
            "user_version": Database.user_version(conn),
            "user_version_floor": int(Database.get_meta(conn, "user_version_floor", "0") or 0),
        }
    with _stats_lock:
        last = dict(LAST_WRITE_STATS)
        max_dw = MAX_DIGEST_WRITES_OBSERVED
    return {
        "role": settings.role,
        "counts": {
            "products": products,
            "digest_nodes": digests_n,
            "repair_applies": repairs,
            "orders": orders_n,
            "change_log": change_log_n,
            "change_log_archive": archive_n,
            "recycle_jobs": jobs_n,
        },
        "recycle": {
            "running_job": dict(running) if running is not None else None,
            "archived_rows": archive_n,
        },
        "sqlite_pages": {
            "page_count": page_count,
            "freelist_pages": freelist,
            "reusable_pages": freelist,
        },
        "versions": vers,
        "last_product_write": last,
        "max_digest_writes_observed": max_dw,
        "digest_writes_limit_per_product_change": 16,
    }
