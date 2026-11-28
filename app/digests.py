"""Hierarchical verification digests.

4096 = 16**3. 商品号 id(1..4096) 映射到槽位 id-1(0..4095)，编码成 3 位十六进制，
形成深度 3、每层 16 叉的摘要树：

    level 0  root  (prefix="")
    level 1  首字符 (16 个)
    level 2  前两字符 (最多 256 个)
    level 3  完整三位 (商品叶，最多 4096 个)

改动一个商品只重算并写入 叶/中类/大类/root 共 4 条摘要（外加商品、流水等，
单事务总行数 <= 8，均远小于 16）。核对时逐层批量做点查，每次点查无论是否
命中都计 1 条读数；差异 <=3 时两边合计读数上界约 290，小于 512。
"""
from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

HEX = "0123456789abcdef"
LEVEL_FOR_WIDTH = {1: 1, 2: 2, 3: 3}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def slot_hex(product_id: int) -> str:
    return f"{product_id - 1:03x}"


_EMPTY_LEAF = sha("gsb-digest:leaf:absent:v1")


def _node_empty(child_hash: str) -> str:
    return sha("gsb-digest:node:v1|" + "|".join([child_hash] * 16))


EMPTY_HASH: dict[int, str] = {3: _EMPTY_LEAF}
EMPTY_HASH[2] = _node_empty(EMPTY_HASH[3])
EMPTY_HASH[1] = _node_empty(EMPTY_HASH[2])
EMPTY_HASH[0] = _node_empty(EMPTY_HASH[1])


def leaf_hash(product_id: int, exists: bool, status: str | None, price_cents: int | None) -> str:
    if not exists:
        return EMPTY_HASH[3]
    return sha(
        "gsb-digest:leaf:v1"
        f"|id={product_id}|status={status or 'on_sale'}|price_cents={price_cents if price_cents is not None else 'null'}"
    )


def node_hash(level: int, child_hashes: list[str]) -> str:
    return sha(f"gsb-digest:node:v1|L{level}|" + "|".join(child_hashes))


def read_digest(conn: sqlite3.Connection, level: int, prefix: str) -> dict[str, Any]:
    """单点读取一条摘要。查不到时返回该层的空树哈希（调用方仍计一次读数，查空也算）。"""
    row = conn.execute(
        "SELECT hash, dcount, updated_seq FROM digest_nodes WHERE level=? AND prefix=?",
        (level, prefix),
    ).fetchone()
    if row is None:
        return {
            "level": level,
            "prefix": prefix,
            "found": False,
            "hash": EMPTY_HASH[level],
            "dcount": 0,
            "updated_seq": 0,
        }
    return {
        "level": level,
        "prefix": prefix,
        "found": True,
        "hash": row["hash"],
        "dcount": int(row["dcount"]),
        "updated_seq": int(row["updated_seq"]),
    }


def _child_keys(parent_level: int, prefix: str) -> list[tuple[int, str]]:
    child_level = parent_level + 1
    if parent_level == 0:
        return [(1, c) for c in HEX]
    # level1 prefix 长度 1 -> level2 prefix 长度 2；level2 -> level3
    return [(child_level, prefix + c) for c in HEX]


def _recompute_parent(
    conn: sqlite3.Connection, parent_level: int, prefix: str, seq: int
) -> int:
    """聚合并写回一个内部节点，返回写入条数（0/1）。空节点删行（仍视为 1 次写）。"""
    children = _child_keys(parent_level, prefix)
    child_level = parent_level + 1
    keys = [k for _, k in children]
    rows = conn.execute(
        "SELECT prefix, hash, dcount FROM digest_nodes WHERE level=? AND prefix >= ? AND prefix <= ?",
        (child_level, keys[0], keys[-1]),
    ).fetchall()
    found = {r["prefix"]: r for r in rows}
    hashes: list[str] = []
    total = 0
    for key in keys:
        r = found.get(key)
        if r is None:
            hashes.append(EMPTY_HASH[child_level])
        else:
            hashes.append(r["hash"])
            total += int(r["dcount"])
    if total == 0:
        conn.execute("DELETE FROM digest_nodes WHERE level=? AND prefix=?", (parent_level, prefix))
        return 1
    h = node_hash(parent_level, hashes)
    conn.execute(
        "INSERT INTO digest_nodes(level,prefix,hash,dcount,updated_seq) VALUES(?,?,?,?,?) "
        "ON CONFLICT(level,prefix) DO UPDATE SET hash=excluded.hash, dcount=excluded.dcount, "
        "updated_seq=excluded.updated_seq",
        (parent_level, prefix, h, total, seq),
    )
    return 1


def rebuild_path(conn: sqlite3.Connection, product_id: int, seq: int) -> int:
    """根据 products 行重建 叶 + 两级内部节点 + root，固定 4 条摘要写。"""
    key = slot_hex(product_id)
    row = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    writes = 0

    if row is None:
        conn.execute("DELETE FROM digest_nodes WHERE level=3 AND prefix=?", (key,))
        writes += 1
    else:
        h = leaf_hash(product_id, True, row["status"], row["price_cents"])
        conn.execute(
            "INSERT INTO digest_nodes(level,prefix,hash,dcount,updated_seq) VALUES(3,?,?,1,?) "
            "ON CONFLICT(level,prefix) DO UPDATE SET hash=excluded.hash, dcount=1, "
            "updated_seq=excluded.updated_seq",
            (key, h, seq),
        )
        writes += 1

    writes += _recompute_parent(conn, 2, key[:2], seq)
    writes += _recompute_parent(conn, 1, key[0], seq)
    writes += _recompute_parent(conn, 0, "", seq)
    return writes


def product_digest(conn: sqlite3.Connection, product_id: int) -> dict[str, Any]:
    key = slot_hex(product_id)
    return read_digest(conn, 3, key)
