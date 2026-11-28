"""Cross-service flows: digest reconciliation + issuance, strict sync,
crash-safe resume/confirm, lost-ACK drill, and cashier source routing."""
from __future__ import annotations

from typing import Any

from . import digests, orders, peer, service
from .config import MAX_DIFFERENCES, DIGEST_READ_BUDGET, settings
from .db import db, now_iso
from .utils import product_to_dict


class ReconcileError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = extra or {}


class _TooMany(Exception):
    def __init__(self, count: int, partial_ids: list[int]):
        self.count = count
        self.partial_ids = partial_ids


class _Budget(Exception):
    pass


# ---------------------------------------------------------------- readers
class LocalReader:
    side = "central"

    def __init__(self) -> None:
        self.snapshot_id: str | None = None
        self.reads = 0
        self.empty_reads = 0
        self.info: dict[str, Any] = {}

    def open(self) -> dict[str, Any]:
        self.info = db.open_snapshot()
        self.snapshot_id = self.info["snapshot_id"]
        return self.info

    def batch(self, keys: list[dict[str, Any]]) -> list[dict[str, Any]]:
        snap = db.snapshot(self.snapshot_id)  # may raise KeyError/Timeout
        with snap.lock:
            items = [digests.read_digest(snap.conn, int(k["level"]), str(k["prefix"])) for k in keys]
        self.reads += len(keys)
        self.empty_reads += sum(1 for it in items if not it["found"])
        return items

    def products(self, ids: list[int]) -> dict[str, dict[str, Any]]:
        snap = db.snapshot(self.snapshot_id)
        out: dict[str, dict[str, Any]] = {}
        with snap.lock:
            for pid in ids:
                row = service.get_product_row(snap.conn, pid)
                out[str(pid)] = product_to_dict(row, side=self.side)
        return out

    def close(self) -> None:
        if self.snapshot_id:
            db.close_snapshot(self.snapshot_id)


class HttpReader:
    def __init__(self, side: str, base_url: str) -> None:
        self.side = side
        self.base_url = base_url
        self.snapshot_id: str | None = None
        self.reads = 0
        self.empty_reads = 0
        self.info: dict[str, Any] = {}

    def open(self) -> dict[str, Any]:
        self.info = peer.open_snapshot(self.base_url, self.side)
        self.snapshot_id = self.info["snapshot_id"]
        return self.info

    def batch(self, keys: list[dict[str, Any]]) -> list[dict[str, Any]]:
        data = peer.snapshot_batch(self.base_url, self.side, self.snapshot_id, keys)
        items = data.get("items", [])
        self.reads += int(data.get("reads", len(keys)))
        self.empty_reads += int(data.get("empty_reads", 0))
        return items

    def products(self, ids: list[int]) -> dict[str, dict[str, Any]]:
        data = peer._request(
            "POST",
            f"{self.base_url}/internal/snapshots/{self.snapshot_id}/products",
            side=self.side,
            json={"ids": ids},
        )
        return data.get("items", {})

    def close(self) -> None:
        if self.snapshot_id:
            peer.close_snapshot(self.base_url, self.side, self.snapshot_id)


# ---------------------------------------------------------------- reconcile
def _child_keys(level: int, prefix: str) -> list[dict[str, Any]]:
    child_level = level + 1
    if level == 0:
        return [{"level": 1, "prefix": c} for c in digests.HEX]
    return [{"level": child_level, "prefix": prefix + c} for c in digests.HEX]


def run_reconcile(*, issue: bool = True) -> dict[str, Any]:
    if settings.role != "central":
        # 任意一边的 /reconcile 都可用：门店侧直接转发给中心编排
        return peer._request("POST", f"{settings.central_url}/reconcile?issue={'true' if issue else 'false'}",
                              side="central", retries=1)

    central = LocalReader()
    store = HttpReader("store", settings.store_url)
    cinfo = central.open()
    try:
        sinfo = store.open()
    except Exception:
        central.close()
        raise

    leaf_prefixes: list[str] = []

    def total_reads() -> int:
        return central.reads + store.reads

    try:
        root_key = [{"level": 0, "prefix": ""}]
        cr = central.batch(root_key)[0]
        sr = store.batch(root_key)[0]

        def drill(level: int, prefix: str, ch: dict[str, Any], sh: dict[str, Any]) -> None:
            if len(leaf_prefixes) > MAX_DIFFERENCES:
                raise _TooMany(len(leaf_prefixes), [int(p, 16) + 1 for p in leaf_prefixes])
            if ch["hash"] == sh["hash"]:
                return
            keys = _child_keys(level, prefix)
            ci = central.batch(keys)
            si = store.batch(keys)
            if total_reads() > DIGEST_READ_BUDGET:
                raise _Budget()
            if level == 2:
                for a, b in zip(ci, si):
                    if a["hash"] != b["hash"]:
                        leaf_prefixes.append(a["prefix"])
                if len(leaf_prefixes) > MAX_DIFFERENCES:
                    raise _TooMany(len(leaf_prefixes), [int(p, 16) + 1 for p in leaf_prefixes])
                return
            for a, b in zip(ci, si):
                if a["hash"] != b["hash"]:
                    drill(level + 1, a["prefix"], a, b)
                    if len(leaf_prefixes) > MAX_DIFFERENCES:
                        raise _TooMany(len(leaf_prefixes), [int(p, 16) + 1 for p in leaf_prefixes])

        try:
            drill(0, "", cr, sr)
        except _TooMany as exc:
            stats = _read_stats(central, store)
            raise ReconcileError(
                "too_many_differences",
                f"差异超过 {MAX_DIFFERENCES} 处（至少发现 {exc.count} 处），不自动发单，原单及名单保留",
                status_code=400,
                extra={
                    "diff_count": exc.count,
                    "partial_product_ids": exc.partial_ids,
                    "limit_differences": MAX_DIFFERENCES,
                    **stats,
                },
            )
        except _Budget:
            stats = _read_stats(central, store)
            raise ReconcileError(
                "read_budget_exceeded",
                f"摘要读取超过 {DIGEST_READ_BUDGET} 条预算，已中止，原单及名单保留",
                status_code=400,
                extra=stats,
            )

        product_ids = sorted({int(p, 16) + 1 for p in leaf_prefixes})
        # 同一快照内取两边商品实值，保证摘要与名单一致时点
        c_products = central.products(product_ids) if product_ids else {}
        s_products = store.products(product_ids) if product_ids else {}
    finally:
        central.close()
        store.close()

    diffs: list[dict[str, Any]] = []
    for pid in product_ids:
        c = c_products.get(str(pid), {"exists": False})
        s = s_products.get(str(pid), {"exists": False})
        if c.get("exists") and s.get("exists"):
            pdiff = c.get("price_cents") != s.get("price_cents")
            sdiff = c.get("status") != s.get("status")
            kind = "price_and_status_mismatch" if pdiff and sdiff else (
                "price_mismatch" if pdiff else "status_mismatch"
            )
        elif c.get("exists"):
            kind = "missing_on_store"
        else:
            kind = "extra_on_store"
        diffs.append({"product_id": pid, "diff_kind": kind, "central": c, "store": s})

    stats = _read_stats(central, store)
    result: dict[str, Any] = {
        "ok": True,
        "consistent": len(diffs) == 0,
        "diff_count": len(diffs),
        "differences": diffs,
        "limit_differences": MAX_DIFFERENCES,
        "budget_reads": DIGEST_READ_BUDGET,
        "central_versions": cinfo,
        "store_versions": sinfo,
        **stats,
    }

    if not diffs:
        result["issued"] = False
        result["order"] = orders.load_order(db)
        result["message"] = "两边摘要一致，无差异，无需发单"
        return result

    if not issue:
        result["issued"] = False
        result["message"] = "issue=false，仅核对未发单"
        return result

    try:
        order = orders.insert_order(
            db,
            central_versions=cinfo,
            store_versions=sinfo,
            diffs=diffs,
            read_stats=stats,
        )
    except RuntimeError as exc:
        # 发单失败：保留原单及名单
        result.update({"ok": False, "issued": False, "order": orders.load_order(db)})
        raise ReconcileError(
            "order_issue_failed",
            f"发单失败，原单及名单保留：{exc}",
            status_code=500,
            extra={**result, **stats},
        ) from exc

    result["issued"] = True
    result["order"] = order
    result["active_order_id"] = order["id"]
    result["message"] = f"发现 {len(diffs)} 处差异，已找齐并发出新单 {order['id']}，新单与名单一并替换"
    return result


def _read_stats(central: LocalReader, store: HttpReader) -> dict[str, Any]:
    total = central.reads + store.reads
    empty_total = central.empty_reads + store.empty_reads
    return {
        "central_reads": central.reads,
        "store_reads": store.reads,
        "reads_total": total,
        "read_total": total,
        "actual_read_count": total,
        "digest_read_count": total,
        "digest_reads": total,
        "reads": total,
        "read_count": total,
        "actual_reads": total,
        "total_reads": total,
        "empty_reads": empty_total,
        "misses": empty_total,
        "query_empty_counted": True,
        "budget_reads": DIGEST_READ_BUDGET,
        "read_budget": DIGEST_READ_BUDGET,
        "max_differences": MAX_DIFFERENCES,
        "within_budget": total <= DIGEST_READ_BUDGET,
    }


# ---------------------------------------------------------------- freshness
def _freshness_for_order(order: dict[str, Any]) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
    central_f = service.freshness(db, int(order.get("central_user_seq") or 0))
    store_f = peer.freshness(
        settings.store_url, "store", int(order.get("store_user_seq") or 0)
    )
    changed: list[str] = []
    if central_f["changed"]:
        changed.append("central")
    if store_f["changed"]:
        changed.append("store")
    return changed, central_f, store_f


def _touch_order_result(order_id: str, result_code: str, **fields: Any) -> dict[str, Any] | None:
    with db.tx() as conn:
        sets = ["last_result=?"]
        params: list[Any] = [result_code]
        for k, v in fields.items():
            sets.append(f"{k}=?")
            params.append(v)
        params.append(order_id)
        conn.execute(f"UPDATE orders SET {', '.join(sets)} WHERE id=?", params)
    return orders.load_order(db, order_id)


# ---------------------------------------------------------------- sync / resume
def strict_sync(order_id: str | None = None) -> dict[str, Any]:
    if settings.role != "central":
        body = {"order_id": order_id} if order_id else {}
        return peer._request("POST", f"{settings.central_url}/sync", side="central", json=body)

    order = orders.load_order(db, order_id)
    if order is None:
        raise ReconcileError("no_order", "没有可用于补同步的单据", status_code=404)

    changed, cf, sf = _freshness_for_order(order)
    if changed:
        updated = _touch_order_result(
            order["id"],
            "skipped_changed_after_issue",
            dirty=1,
            note=f"发单后 {','.join(changed)} 边另有改动，按规则跳过补同步，原单保留",
        )
        return {
            "ok": True,
            "synced": False,
            "skipped": True,
            "skip_reason": "changed_after_issue",
            "reason": "changed_after_issue",
            "changed_sides": changed,
            "central_freshness": cf,
            "store_freshness": sf,
            "order": updated,
            "message": "发单后任一边另有改动，本次补同步已跳过；请重新核对发新单",
        }

    return settle_order(order["id"], mode="strict")


def resume(order_id: str | None = None) -> dict[str, Any]:
    if settings.role != "central":
        body = {"order_id": order_id} if order_id else {}
        path = f"/orders/{order_id}/resume" if order_id else "/resume"
        return peer._request("POST", f"{settings.central_url}{path}", side="central", json=body)

    order = orders.load_order(db, order_id)
    if order is None:
        raise ReconcileError("no_order", "没有可续办的原单", status_code=404)
    return settle_order(order["id"], mode="resume")


def confirm_order(order_id: str | None = None) -> dict[str, Any]:
    if settings.role != "central":
        oid = order_id or "latest"
        return peer._request(
            "POST", f"{settings.central_url}/orders/{oid}/confirm", side="central", json={}
        )
    order = orders.load_order(db, order_id)
    if order is None:
        raise ReconcileError("no_order", "没有可确认的单据", status_code=404)
    return settle_order(order["id"], mode="confirm_only")


def _item_spec(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "product_id": item["product_id"],
        "store_exists": item["store_exists"],
        "store_version": item["store_version"],
        "target_exists": item["target_exists"],
        "target_price_cents": item["target_price_cents"],
        "target_status": item["target_status"],
    }


def settle_order(order_id: str, *, mode: str) -> dict[str, Any]:
    """对照门店持久化台账做幂等结算：补写缺失项 -> 读取台账 -> 中心确认 ->
    依据“是否另有改动”决定收银是否恢复门店来源。"""
    order = orders.load_order(db, order_id)
    if order is None:
        raise ReconcileError("no_order", "原单不存在", status_code=404)

    ledger1 = peer.repair_ledger(settings.store_url, "store", order_id)
    committed_map = {str(e["product_id"]): e for e in ledger1.get("entries", [])}

    # 中心侧若在发单后又改了同一商品，不拿旧单目标覆盖式推进，标记 stale
    central_now = service.products_batch(db, list(order["product_ids"]))["items"]
    stale_central: set[int] = set()
    specs_to_apply: list[dict[str, Any]] = []
    for item in order["items"]:
        pid = item["product_id"]
        if str(pid) in committed_map:
            continue
        now_c = central_now.get(str(pid), {"exists": False})
        pinned_v = int(item["central_version"] or 0)
        central_moved = (
            int(now_c.get("version") or 0) > pinned_v
            or bool(now_c.get("exists")) != bool(item["central_exists"])
            or now_c.get("price_cents") != item["central_price_cents"]
            or now_c.get("status") != item["central_status"]
        )
        if central_moved:
            stale_central.add(pid)
            continue
        specs_to_apply.append(_item_spec(item))

    apply_result: dict[str, Any] | None = None
    if mode != "confirm_only" and specs_to_apply:
        apply_result = peer.repair_apply(
            settings.store_url,
            "store",
            {"order_id": order_id, "items": specs_to_apply, "mode": mode},
        )

    ledger2 = peer.repair_ledger(settings.store_url, "store", order_id)
    committed_map = {str(e["product_id"]): e for e in ledger2.get("entries", [])}

    apply_outcomes = {}
    if apply_result:
        apply_outcomes = {str(r["product_id"]): r for r in apply_result.get("results", [])}

    changed_sides, cf, sf = _freshness_for_order(order)
    other_changed = bool(changed_sides)

    all_committed = all(str(pid) in committed_map for pid in order["product_ids"])
    unresolved: list[int] = []
    conflicts: list[dict[str, Any]] = []

    ts = now_iso()
    with db.tx() as conn:
        for item in order["items"]:
            pid = item["product_id"]
            key = str(pid)
            entry = committed_map.get(key)
            outcome = apply_outcomes.get(key)
            if entry is not None:
                conn.execute(
                    "UPDATE order_items SET item_status='confirmed', store_committed=1, central_confirmed=1, "
                    "applied_version=?, last_outcome='ledger_committed' WHERE order_id=? AND product_id=?",
                    (int(entry["product_version"]), order_id, pid),
                )
            elif pid in stale_central:
                unresolved.append(pid)
                conn.execute(
                    "UPDATE order_items SET item_status='stale', last_outcome='central_changed_after_issue', "
                    "conflict_reason='central_changed_after_issue' WHERE order_id=? AND product_id=?",
                    (order_id, pid),
                )
                conflicts.append({"product_id": pid, "reason": "central_changed_after_issue"})
            elif outcome is not None and outcome.get("outcome") == "conflict":
                unresolved.append(pid)
                conn.execute(
                    "UPDATE order_items SET item_status='conflict', last_outcome='store_changed_after_issue', "
                    "conflict_reason=? WHERE order_id=? AND product_id=?",
                    (outcome.get("reason", "version_mismatch"), order_id, pid),
                )
                conflicts.append({"product_id": pid, "reason": outcome.get("reason"), "actual": outcome.get("actual")})
            else:
                unresolved.append(pid)

        if all_committed and not other_changed:
            conn.execute(
                "UPDATE orders SET status='completed', phase='restored', clean=1, dirty=0, "
                "cashier_source='store', central_user_seq=?, store_user_seq=?, confirmed_at=COALESCE(confirmed_at,?), "
                "completed_at=?, last_result=?, note=? WHERE id=?",
                (
                    cf["current_user_seq"], sf["current_user_seq"], ts, ts,
                    f"{mode}_ok_restored",
                    "中心已确认补写，且发单后无其他改动，收银恢复查询门店",
                    order_id,
                ),
            )
        elif all_committed and other_changed:
            conn.execute(
                "UPDATE orders SET status='confirmed', phase='confirmed_but_held_dirty', clean=0, dirty=1, "
                "cashier_source='central', confirmed_at=COALESCE(confirmed_at,?), last_result=?, note=? WHERE id=?",
                (
                    ts, f"{mode}_confirmed_but_dirty",
                    "中心已确认补写，但发单后存在其他改动，收银暂继续查中心；请重新核对发新单",
                    order_id,
                ),
            )
        else:
            conn.execute(
                "UPDATE orders SET status='pending', phase='incomplete_or_conflict', dirty=?, "
                "cashier_source='central', last_result=?, note=? WHERE id=?",
                (
                    1 if other_changed else 0,
                    f"{mode}_incomplete",
                    "仍有商品未完成补写/确认（可能版本冲突），收银继续查中心，可凭原单再次续办",
                    order_id,
                ),
            )

    refreshed = orders.load_order(db, order_id)
    return {
        "ok": True,
        "mode": mode,
        "order_id": order_id,
        "synced": refreshed["status"] == "completed",
        "restored": refreshed["restored"],
        "cashier_source": refreshed["cashier_source"],
        "all_committed": all_committed,
        "other_changed_after_issue": other_changed,
        "changed_sides": changed_sides,
        "central_freshness": cf,
        "store_freshness": sf,
        "store_ledger": ledger2,
        "apply": apply_result,
        "unresolved_product_ids": unresolved,
        "conflicts": conflicts,
        "stale_central_product_ids": sorted(stale_central),
        "order": refreshed,
        "message": refreshed["status_label_zh"],
    }


# ---------------------------------------------------------------- lost-ACK drill
def drill_lost_ack(order_id: str | None = None, product_id: int | None = None) -> dict[str, Any]:
    """门店独立提交补写，但不把确认送达中心（模拟 ACK 丢失）。

    可打在中心或门店任一侧：打在门店时，门店会先向中心索取原单条目再本地提交。
    """
    if settings.role == "store":
        return _store_side_lost_ack(order_id, product_id)

    order = orders.load_order(db, order_id)
    if order is None:
        raise ReconcileError("no_order", "没有可演练的单据", status_code=404)

    item = _pick_drill_item(order, product_id)
    # 直接让门店提交；中心随后故意不调用 confirm —— 确认丢失
    receipt = peer.repair_apply(
        settings.store_url, "store",
        {"order_id": order["id"], "items": [_item_spec(item)], "drill": "lost_confirmation"},
    )
    target = next((r for r in receipt.get("results", []) if int(r["product_id"]) == int(item["product_id"])), None)
    central_after = orders.load_order(db, order["id"])
    store_actual = peer.actual_product(settings.store_url, "store", int(item["product_id"]))
    return {
        "ok": True,
        "drill": "store_committed_but_confirmation_lost",
        "confirmation_delivered_to_central": False,
        "order_id": order["id"],
        "product_id": item["product_id"],
        "store_commit_receipt": target,
        "store_actual": store_actual,
        "central_order_status_after_drill": central_after["status"],
        "central_order": {
            "id": central_after["id"],
            "status": central_after["status"],
            "phase": central_after["phase"],
            "confirmed": central_after["confirmed"],
        },
        "how_to_verify": {
            "store_price_and_version": f"GET {settings.store_url}/products/{item['product_id']}/actual",
            "central_order_status": f"GET {settings.central_url}/orders/{order['id']}",
            "recover": f"POST /orders/{order['id']}/resume",
        },
        "message": "门店已独立提交补写，确认未送达中心；现在可分别查门店实价/版本与中心单据状态",
    }


def _pick_drill_item(order: dict[str, Any], product_id: int | None) -> dict[str, Any]:
    if product_id is not None:
        for it in order["items"]:
            if int(it["product_id"]) == int(product_id):
                return it
        raise ReconcileError("item_not_in_order", f"商品 {product_id} 不在单 {order['id']} 名单内", status_code=404)
    if not order["items"]:
        raise ReconcileError("empty_order", "单据名单为空，无法演练", status_code=409)
    return order["items"][0]


def _store_side_lost_ack(order_id: str | None, product_id: int | None) -> dict[str, Any]:
    # 门店独立演练：从中心取原单（若未给 order_id 则取 active）
    oid = order_id or "latest"
    central_order = peer.get_order(settings.central_url, "central", oid) if order_id else peer.active_order(
        settings.central_url, "central"
    )
    real_id = central_order.get("id") or central_order.get("order_id")
    if not real_id:
        raise ReconcileError("no_order", "中心暂无单据", status_code=404)
    item = _pick_drill_item(central_order, product_id)
    receipt = service.repair_apply_batch(db, real_id, [_item_spec(item)])
    one = receipt["results"][0]
    actual = service.actual_product(db, int(item["product_id"]))
    return {
        "ok": True,
        "drill": "store_local_commit_then_lose_ack",
        "confirmation_delivered_to_central": False,
        "order_id": real_id,
        "product_id": item["product_id"],
        "store_commit_receipt": one,
        "store_actual": actual,
        "central_order_status_hint": central_order.get("status"),
        "message": "门店已在本地 SQLite 独立提交补写并记录幂等台账，ACK 不会自动发送；请分别查询两边",
    }


# ---------------------------------------------------------------- cashier
def cashier(ids: list[int] | None = None) -> dict[str, Any]:
    ids = [int(i) for i in (ids or []) if 1 <= int(i) <= 4096]
    seen: list[int] = []
    for i in ids:
        if i not in seen:
            seen.append(i)

    # 解析“待处理名单”：只有中心持单；门店侧通过内部接口获取
    active: dict[str, Any] | None
    if settings.role == "central":
        active = orders.load_order(db)
    else:
        try:
            active = peer.active_order(settings.central_url, "central")
        except peer.PeerError:
            active = None

    hold_central = bool(active and active.get("cashier_source") == "central")
    pending_ids: list[int] = list(active.get("product_ids", [])) if hold_central and active else []
    pending_set = set(pending_ids)

    if not seen:
        seen = list(pending_ids) if pending_ids else []

    central_ids = [i for i in seen if i in pending_set]
    store_ids = [i for i in seen if i not in pending_set]

    central_items: dict[str, dict[str, Any]] = {}
    store_items: dict[str, dict[str, Any]] = {}

    if settings.role == "central":
        if central_ids:
            central_items = service.products_batch(db, central_ids)["items"]
        if store_ids:
            store_items = peer.products_batch(settings.store_url, "store", store_ids).get("items", {})
    else:
        if store_ids:
            store_items = service.products_batch(db, store_ids)["items"]
        if central_ids:
            central_items = peer.products_batch(settings.central_url, "central", central_ids).get("items", {})

    items: list[dict[str, Any]] = []
    for pid in seen:
        key = str(pid)
        if pid in pending_set:
            raw = central_items.get(key) or {"exists": False, "product_id": pid, "id": pid}
            side = "central"
            pending = True
        else:
            raw = store_items.get(key) or {"exists": False, "product_id": pid, "id": pid}
            side = "store"
            pending = False
        entry = dict(raw)
        entry["product_id"] = pid
        entry["id"] = pid
        entry["source"] = side
        entry["side"] = side
        entry["source_side"] = side
        entry["source_label"] = "中心" if side == "central" else "门店"
        entry["pending"] = pending
        items.append(entry)

    return {
        "ok": True,
        "role_serving": settings.role,
        "items": items,
        "products": items,
        "results": items,
        "data": items,
        "ids": seen,
        "requested_ids": seen,
        "pending_ids": pending_ids,
        "central_ids": central_ids,
        "store_ids": store_ids,
        "sources": {"central": len(central_ids), "store": len(store_ids)},
        "active_order_id": active.get("id") if active else None,
        "cashier_source": "central" if hold_central else "store",
        "routing": {
            "pending_products": "central",
            "other_products": "store",
            "restored_to_store": not hold_central,
        },
        "message": (
            f"待处理商品 {central_ids} 查中心，其余 {store_ids} 查门店；来源已逐条标明"
            if hold_central else "无挂起单据（或单据已完成），全部商品查门店"
        ),
    }
