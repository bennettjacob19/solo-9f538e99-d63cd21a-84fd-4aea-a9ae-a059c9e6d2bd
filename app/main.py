"""FastAPI entrypoint. 同一套代码以 ROLE=central|store 运行两份，各自连接
独立的 SQLite 文件（容器内 /data 卷）。"""
from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI, Path, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from . import digests, orders, orchestrator, peer, recycle, service
from .config import (
    DIGEST_READ_BUDGET,
    KEEP_RECENT_MAX,
    MAX_DIFFERENCES,
    PRODUCT_MAX,
    PRODUCT_MIN,
    STEP_ACCESS_BUDGET,
    settings,
)
from .db import db
from .ui_html import CONSOLE_HTML
from .utils import normalize_target, validate_product_id

app = FastAPI(
    title=f"促销改价核对与补同步系统 — 当前节点：{settings.role}",
    description=(
        "中心(central)与门店(store)两个独立 FastAPI 服务 + 独立 SQLite 卷。\n\n"
        "推荐演练顺序：\n"
        "1. 分别在中心 /docs 对商品 1~4096 改价（默认只写当前节点；side=both 可双写），"
        "或只调中心制造漏同步；\n"
        "2. POST /reconcile 核对摘要：差异≤3 自动找齐并发单，返回实读数（合计≤512，查空也算）；\n"
        "3. GET /cashier?ids=... 收银对单：待处理商品查中心，其余查门店，逐条标明来源；\n"
        "4. POST /sync 凭最新单补同步（发单后任一边另有改动则跳过）；\n"
        "5. POST /drill/lost-ack 演练门店已提交但确认丢失，再分别查门店实价/版本、中心单据状态；\n"
        "6. 重启单边或两边后 POST /orders/{id}/resume 凭原单续办（同单同商品只补写一次、不覆盖后改价）；\n"
        "7. 中心确认且发单后无其他改动，单据 completed/restored，收银恢复查门店。\n"
        "8. 本库流水回收：POST /recycle/jobs（keep_recent=0..64）受理，POST /recycle/jobs/{回收号}/advance 逐行推进，\n"
        "   每步读+复制+删逐行访问≤64，单步失败可凭原回收号续推，回收不改全局/人工版本，腾出页回 freelist 复用。"
    ),
    version="1.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------- error mapping
@app.exception_handler(orchestrator.ReconcileError)
async def reconcile_error_handler(_: Request, exc: orchestrator.ReconcileError):
    content: dict[str, Any] = {
        "ok": False,
        "error": exc.code,
        "code": exc.code,
        "detail": exc.message,
        "message": exc.message,
    }
    content.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.exception_handler(peer.PeerError)
async def peer_error_handler(_: Request, exc: peer.PeerError):
    return JSONResponse(
        status_code=502,
        content={"ok": False, "error": "peer_unavailable", "detail": str(exc), "side": exc.side, "peer_status": exc.status_code, "peer_body": exc.body},
    )


@app.exception_handler(recycle.RecycleError)
async def recycle_error_handler(_: Request, exc: recycle.RecycleError):
    content: dict[str, Any] = {
        "ok": False,
        "error": exc.code,
        "code": exc.code,
        "detail": exc.message,
        "message": exc.message,
    }
    content.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.exception_handler(ValueError)
async def value_error_handler(_: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"ok": False, "error": "bad_request", "detail": str(exc), "message": str(exc)})


# ---------------------------------------------------------------- meta / health
@app.get("/", tags=["00-系统"], summary="服务信息与接口索引")
def root():
    return {
        "service": "gsb-price-reconcile",
        "role": settings.role,
        "side": settings.role,
        "port_hint": "central=http://localhost:8000 store=http://localhost:8001",
        "docs": "/docs",
        "console": "/ui",
        "product_id_range": [PRODUCT_MIN, PRODUCT_MAX],
        "rules": {
            "max_differences_for_order": MAX_DIFFERENCES,
            "digest_read_budget_total": DIGEST_READ_BUDGET,
            "max_digest_writes_per_product_change": 16,
            "recycle_keep_recent_max": KEEP_RECENT_MAX,
            "recycle_step_access_budget": STEP_ACCESS_BUDGET,
        },
        "endpoints": {
            "change_price": "POST /products/{product_id}/price",
            "delist": "POST /products/{product_id}/delist",
            "actual": "GET /products/{product_id}/actual",
            "reconcile": "POST /reconcile",
            "latest_order": "GET /orders/latest",
            "cashier": "GET /cashier?ids=1,2,3",
            "sync_latest": "POST /sync",
            "resume_order": "POST /orders/{order_id}/resume",
            "confirm_order": "POST /orders/{order_id}/confirm",
            "drill_lost_ack": "POST /drill/lost-ack",
            "store_actual_alias": "GET /store/products/{product_id}/actual",
            "central_order_alias": "GET /central/orders/latest",
            "recycle_start": "POST /recycle/jobs  body {keep_recent: 0..64}",
            "recycle_advance": "POST /recycle/jobs/{job_id}/advance",
            "recycle_archive": "GET /recycle/archive",
            "stats": "GET /stats",
        },
    }


@app.get("/ui", tags=["00-系统"], response_class=HTMLResponse, include_in_schema=False)
def ui():
    return CONSOLE_HTML


@app.get("/health", tags=["00-系统"], summary="健康检查")
def health():
    v = db.versions()
    return {"status": "ok", "ok": True, "role": settings.role, "side": settings.role, **v}


@app.get("/healthz", tags=["00-系统"], include_in_schema=False)
def healthz():
    return {"status": "ok", "role": settings.role}


@app.get("/version", tags=["00-系统"], summary="本边全局版本与用户改动版本")
def version():
    return {"role": settings.role, **db.versions()}


@app.get("/stats", tags=["00-系统"], summary="行数/摘要写放大统计")
def get_stats():
    return service.stats(db)


@app.post("/admin/reset", tags=["00-系统"], summary="清空本边数据（演练/测试用，ALLOW_RESET=0 可关闭）")
def reset():
    if not settings.allow_reset:
        return JSONResponse(status_code=403, content={"ok": False, "error": "reset_disabled"})
    db.reset()
    return {"ok": True, "role": settings.role, "reset": True}


@app.get("/digest/root", tags=["20-核对发单"], summary="本边根摘要（点查一次计一条读数，查空也算）")
def digest_root():
    with db.read_tx() as conn:
        node = digests.read_digest(conn, 0, "")
    return {"role": settings.role, "node": node, "reads": 1}


@app.get("/digest/product/{product_id}", tags=["20-核对发单"], summary="本商品对应的 叶/两级节点/根 摘要")
def digest_for_product(product_id: int = Path(..., ge=1, le=PRODUCT_MAX)):
    key = digests.slot_hex(product_id)
    with db.read_tx() as conn:
        nodes = [
            digests.read_digest(conn, 3, key),
            digests.read_digest(conn, 2, key[:2]),
            digests.read_digest(conn, 1, key[0]),
            digests.read_digest(conn, 0, ""),
        ]
    return {
        "role": settings.role,
        "product_id": product_id,
        "slot_hex": key,
        "nodes": nodes,
        "digest_writes_per_product_change": 4,
        "write_limit_per_product_change": 16,
    }


# ---------------------------------------------------------------- products
@app.get("/products", tags=["10-商品"], summary="商品列表或按 ids 批量查本边实价")
def list_products(
    ids: str | None = Query(default=None, description="逗号分隔商品号，如 1,2,3"),
    limit: int = Query(default=50, ge=1, le=4096),
):
    if ids:
        id_list = [int(x) for x in ids.replace(" ", "").split(",") if x]
        return service.products_batch(db, id_list)
    from .utils import product_to_dict
    with db.read_tx() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY id LIMIT ?", (limit,)).fetchall()
    return {"side": settings.role, "items": [product_to_dict(r, side=settings.role) for r in rows]}


@app.get("/products/{product_id}", tags=["10-商品"], summary="查本边商品（不存在返回 exists=false）")
def get_product(product_id: int = Path(..., ge=1, le=PRODUCT_MAX)):
    return service.actual_product(db, product_id)


@app.get("/products/{product_id}/actual", tags=["10-商品"], summary="查本边实价及版本（演练确认丢失后用）")
def get_actual(product_id: int = Path(..., ge=1, le=PRODUCT_MAX)):
    return service.actual_product(db, product_id)


@app.get("/products/{product_id}/price", tags=["10-商品"], summary="查本边价格/状态/版本（actual 别名）")
def get_price(product_id: int = Path(..., ge=1, le=PRODUCT_MAX)):
    return service.actual_product(db, product_id)


def _pick_price(body: dict[str, Any] | None, query_price: Any) -> Any:
    if query_price is not None:
        return query_price
    if not body:
        return None
    for k in ("price", "amount", "price_yuan", "new_price", "value"):
        if body.get(k) is not None:
            return body[k]
    return None


def _mutation_response(product_id: int, action: str, body: dict[str, Any] | None, query_price: Any, query_side: str | None):
    body = body or {}
    price = _pick_price(body, query_price)
    price_cents = body.get("price_cents")
    target = normalize_target(query_side or body.get("target") or body.get("side"), body)

    sides = [settings.role] if target == "local" else (["central"] if target == "central" else ["store"] if target == "store" else ["central", "store"])
    spec = {"action": action, "price": price, "price_cents": price_cents}
    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for side in sides:
        try:
            if side == settings.role:
                results[side] = service.apply_user_mutation(db, product_id, action, price=price, price_cents=price_cents)
            else:
                base = settings.central_url if side == "central" else settings.store_url
                results[side] = peer.internal_write(base, side, product_id, {**spec, "origin": "user"})
        except peer.PeerError as exc:
            errors[side] = str(exc)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": "bad_price", "detail": str(exc)})

    primary = results.get(settings.role) or next(iter(results.values()), None)
    if errors and not results:
        return JSONResponse(status_code=502, content={"ok": False, "error": "write_failed", "errors": errors})
    resp: dict[str, Any] = {
        "ok": True,
        "product_id": product_id,
        "action": action,
        "target": target,
        "sides_written": list(results.keys()),
        "results": results,
        "errors": errors or None,
        "hint": "默认只写当前节点；模拟漏同步：只调中心本接口即可，或 target=central",
    }
    if primary:
        for k in ("price", "price_cents", "status", "version", "write_stats", "digest_writes", "rows_written", "write_count"):
            if k in primary:
                resp[k] = primary[k]
        ws = primary.get("write_stats") or {}
        resp["row_writes"] = ws.get("row_writes", primary.get("write_count"))
        resp["digest_write_count"] = ws.get("digest_writes", primary.get("digest_writes"))
        resp["digest_write_limit"] = ws.get("digest_write_limit", 16)
        resp["max_writes_per_change"] = 16
        resp["within_digest_limit"] = ws.get("within_digest_limit", True)
        resp["within_total_limit"] = ws.get("within_total_limit", True)
        resp["max_writes"] = 16
    return resp


@app.post("/products/{product_id}/price", tags=["10-商品"], summary="改价（商品号 1~4096；默认只写本边，side=both 双写）")
def change_price(
    product_id: int = Path(..., ge=1, le=PRODUCT_MAX),
    body: dict[str, Any] | None = Body(
        default=None,
        examples={
            "local": {"summary": "只写当前服务（在中心 /docs 上即只写中心，模拟漏同步）", "value": {"price": 19.9}},
            "both": {"summary": "两边双写", "value": {"price": 19.9, "side": "both"}},
        },
    ),
    price: float | None = Query(default=None, description="也可用 query 传价"),
    side: str | None = Query(default=None, description="local(默认)|central|store|both"),
):
    return _mutation_response(product_id, "price", body, price, side)


@app.post("/products/{product_id}/delist", tags=["10-商品"], summary="下架（默认只写本边，可只写一边模拟漏同步）")
def delist(
    product_id: int = Path(..., ge=1, le=PRODUCT_MAX),
    body: dict[str, Any] | None = Body(
        default=None,
        examples={"default": {"summary": "只下架中心一边", "value": {"side": "central"}}},
    ),
    side: str | None = Query(default=None),
):
    return _mutation_response(product_id, "delist", body, None, side)


@app.post("/products/{product_id}/off-shelf", tags=["10-商品"], include_in_schema=False)
def off_shelf(product_id: int = Path(..., ge=1, le=PRODUCT_MAX), body: dict | None = Body(None), side: str | None = Query(None)):
    return _mutation_response(product_id, "delist", body, None, side)


@app.post("/products/{product_id}/relist", tags=["10-商品"], summary="重新上架")
def relist(product_id: int = Path(..., ge=1, le=PRODUCT_MAX), body: dict | None = Body(None), side: str | None = Query(None)):
    return _mutation_response(product_id, "relist", body, None, side)


@app.put("/products/{product_id}", tags=["10-商品"], summary="整体写入：{price,status,side}")
def put_product(
    product_id: int = Path(..., ge=1, le=PRODUCT_MAX),
    body: dict[str, Any] = Body(...),
    side: str | None = Query(default=None),
):
    action = body.get("action") or ("delist" if body.get("status") == "delisted" else "price")
    return _mutation_response(product_id, action, body, body.get("price"), side)


# ---------------------------------------------------------------- internal: writes/products
@app.post("/internal/products/{product_id}/write", tags=["90-内部"], include_in_schema=False)
def internal_write(product_id: int, spec: dict[str, Any] = Body(...)):
    validate_product_id(product_id)
    action = spec.get("action", "price")
    return service.apply_user_mutation(
        db,
        product_id,
        action,
        price=spec.get("price"),
        price_cents=spec.get("price_cents"),
        origin=spec.get("origin", "user"),
        order_id=spec.get("order_id"),
    )


@app.get("/internal/products/{product_id}", tags=["90-内部"], include_in_schema=False)
def internal_get_product(product_id: int):
    return service.actual_product(db, product_id)


@app.post("/internal/products/batch", tags=["90-内部"], include_in_schema=False)
def internal_batch_products(body: dict[str, Any] = Body(...)):
    return service.products_batch(db, [int(x) for x in body.get("ids", [])])


@app.get("/internal/freshness", tags=["90-内部"], include_in_schema=False)
def internal_freshness(since_user_seq: int = Query(0)):
    return service.freshness(db, since_user_seq)


# ---------------------------------------------------------------- internal: snapshots
@app.post("/internal/snapshots", tags=["90-内部"], include_in_schema=False)
def open_snapshot():
    return db.open_snapshot()


@app.post("/internal/snapshots/{sid}/batch", tags=["90-内部"], include_in_schema=False)
def snapshot_batch(sid: str, body: dict[str, Any] = Body(...)):
    try:
        snap = db.snapshot(sid)
    except KeyError:
        return JSONResponse(status_code=404, content={"ok": False, "error": "snapshot_not_found"})
    except TimeoutError:
        return JSONResponse(status_code=410, content={"ok": False, "error": "snapshot_expired"})
    keys = body.get("keys", [])
    from . import digests
    with snap.lock:
        items = [digests.read_digest(snap.conn, int(k["level"]), str(k["prefix"])) for k in keys]
    empty = sum(1 for it in items if not it["found"])
    return {"items": items, "reads": len(keys), "empty_reads": empty}


@app.post("/internal/snapshots/{sid}/products", tags=["90-内部"], include_in_schema=False)
def snapshot_products(sid: str, body: dict[str, Any] = Body(...)):
    try:
        snap = db.snapshot(sid)
    except (KeyError, TimeoutError):
        return JSONResponse(status_code=404, content={"ok": False, "error": "snapshot_not_found"})
    ids = [int(x) for x in body.get("ids", [])]
    out: dict[str, Any] = {}
    with snap.lock:
        for pid in ids:
            row = service.get_product_row(snap.conn, pid)
            out[str(pid)] = product_to_dict_local(row, settings.role)
    return {"items": out}


def product_to_dict_local(row, side):
    from .utils import product_to_dict
    return product_to_dict(row, side=side)


@app.post("/internal/snapshots/{sid}/close", tags=["90-内部"], include_in_schema=False)
def close_snapshot(sid: str):
    db.close_snapshot(sid)
    return {"ok": True}


# ---------------------------------------------------------------- internal: repair / orders
@app.post("/internal/repair/apply", tags=["90-内部"], include_in_schema=False)
def internal_repair_apply(body: dict[str, Any] = Body(...)):
    order_id = body["order_id"]
    items = body.get("items", [])
    return service.repair_apply_batch(db, order_id, items)


@app.get("/internal/repair/{order_id}", tags=["90-内部"], include_in_schema=False)
def internal_repair_ledger(order_id: str):
    return service.repair_ledger(db, order_id)


@app.get("/internal/active-order", tags=["90-内部"], include_in_schema=False)
def internal_active_order():
    order = orders.load_order(db)
    return order or {"id": None, "order_id": None, "cashier_source": "store", "product_ids": [], "items": []}


@app.get("/internal/orders/{order_id}", tags=["90-内部"], include_in_schema=False)
def internal_get_order(order_id: str):
    order = orders.load_order(db, order_id)
    if order is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "order_not_found"})
    return order


# ---------------------------------------------------------------- reconcile
@app.post("/reconcile", tags=["20-核对发单"], summary="核对两边摘要；差异≤3 找齐并发新单（返回实读数，预算512）")
def reconcile_post(body: dict[str, Any] | None = Body(None)):
    issue = True
    if body and body.get("issue") is False:
        issue = False
    return orchestrator.run_reconcile(issue=issue)


@app.get("/reconcile", tags=["20-核对发单"], summary="同 POST /reconcile（GET 便于浏览器/演练）")
def reconcile_get(issue: bool = Query(True)):
    return orchestrator.run_reconcile(issue=issue)


@app.post("/verify", tags=["20-核对发单"], summary="/reconcile 的别名")
def verify_alias(body: dict | None = Body(None)):
    issue = not (body and body.get("issue") is False)
    return orchestrator.run_reconcile(issue=issue)


@app.post("/check", tags=["20-核对发单"], include_in_schema=False)
def check_alias(body: dict | None = Body(None)):
    return orchestrator.run_reconcile(issue=True)


@app.post("/orders/reconcile", tags=["20-核对发单"], include_in_schema=False)
def orders_reconcile_alias(body: dict | None = Body(None)):
    return orchestrator.run_reconcile(issue=True)


@app.post("/api/reconcile", tags=["20-核对发单"], include_in_schema=False)
def api_reconcile_alias(body: dict | None = Body(None)):
    return orchestrator.run_reconcile(issue=True)


@app.get("/diff", tags=["20-核对发单"], include_in_schema=False)
def diff_alias_get():
    return orchestrator.run_reconcile(issue=True)


@app.get("/compare", tags=["20-核对发单"], include_in_schema=False)
def compare_alias_get():
    return orchestrator.run_reconcile(issue=False)


# ---------------------------------------------------------------- orders query
@app.get("/orders", tags=["30-单据"], summary="单据历史（不含完整名单明细）")
def list_orders(limit: int = Query(50, ge=1, le=500)):
    return {"orders": orders.list_orders(db, limit), "active_order_id": orders.get_active_order_id(db)}


@app.post("/orders", tags=["20-核对发单"], summary="POST /orders 等价于 /reconcile（核对并发新单）")
def create_order_alias(body: dict[str, Any] | None = Body(None)):
    issue = not (body and body.get("issue") is False)
    return orchestrator.run_reconcile(issue=issue)


@app.get("/orders/latest", tags=["30-单据"], summary="最新/当前原单及名单")
@app.get("/api/orders/latest", include_in_schema=False)
def latest_order():
    order = orders.load_order(db)
    if order is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "no_order", "message": "暂无单据"})
    return order


@app.get("/orders/active", tags=["30-单据"], include_in_schema=False)
def active_order_alias():
    return latest_order()


@app.get("/current-order", tags=["30-单据"], include_in_schema=False)
def current_order_alias():
    return latest_order()


@app.get("/order", tags=["30-单据"], include_in_schema=False)
def order_singular_alias():
    return latest_order()


@app.get("/orders/{order_id}", tags=["30-单据"], summary="按原单号查单（重启后续办用）")
def get_order(order_id: str):
    order = orders.load_order(db, order_id)
    if order is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "order_not_found", "order_id": order_id})
    return order


@app.get("/orders/{order_id}/status", tags=["30-单据"], summary="只看中心单据状态")
def get_order_status(order_id: str):
    order = orders.load_order(db, order_id)
    if order is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "order_not_found", "order_id": order_id})
    return {
        "order_id": order["id"],
        "id": order["id"],
        "status": order["status"],
        "state": order["status"],
        "phase": order["phase"],
        "pending": order["pending"],
        "confirmed": order["confirmed"],
        "restored": order["restored"],
        "cashier_source": order["cashier_source"],
        "product_ids": order["product_ids"],
        "status_label_zh": order["status_label_zh"],
    }


@app.get("/central/orders/latest", tags=["30-单据"], summary="中心单据状态（别名，任意节点可调）")
def central_latest_proxy():
    if settings.role == "central":
        return latest_order()
    return peer._request("GET", f"{settings.central_url}/orders/latest", side="central")


@app.get("/central/orders/{order_id}", tags=["30-单据"], include_in_schema=False)
def central_order_proxy(order_id: str):
    if settings.role == "central":
        return get_order(order_id)
    return peer._request("GET", f"{settings.central_url}/central/orders/{order_id}", side="central")


@app.get("/orders/{order_id}/ledger", tags=["50-重启续办"], summary="该单在门店侧的幂等补写台账（同单同商品至多一行）")
def order_ledger(order_id: str):
    if settings.role == "store":
        return service.repair_ledger(db, order_id)
    return peer.repair_ledger(settings.store_url, "store", order_id)


@app.get("/orders/{order_id}/repairs", tags=["50-重启续办"], include_in_schema=False)
def order_repairs_alias(order_id: str):
    return order_ledger(order_id)


# ---------------------------------------------------------------- sync / resume / confirm
@app.post("/sync", tags=["40-补同步"], summary="凭最新单补同步；发单后任一边另有改动则跳过")
def sync_latest(body: dict[str, Any] | None = Body(None)):
    oid = (body or {}).get("order_id")
    return orchestrator.strict_sync(oid)


@app.post("/api/sync", tags=["40-补同步"], include_in_schema=False)
def api_sync(body: dict | None = Body(None)):
    return orchestrator.strict_sync((body or {}).get("order_id"))


@app.post("/replenish", tags=["40-补同步"], include_in_schema=False)
def replenish_alias(body: dict | None = Body(None)):
    return orchestrator.strict_sync((body or {}).get("order_id"))


@app.post("/resync", tags=["40-补同步"], include_in_schema=False)
def resync_alias(body: dict | None = Body(None)):
    return orchestrator.strict_sync((body or {}).get("order_id"))


@app.post("/orders/latest/sync", tags=["40-补同步"], summary="对最新单执行严格补同步")
def sync_latest_path(body: dict | None = Body(None)):
    return orchestrator.strict_sync("latest")


@app.post("/orders/{order_id}/sync", tags=["40-补同步"], summary="凭指定原单补同步（有其他改动则跳过）")
def sync_by_id(order_id: str, body: dict | None = Body(None)):
    return orchestrator.strict_sync(order_id)


@app.post("/resume", tags=["50-重启续办"], summary="凭原单续办（默认当前单；同单同商品只补写一次，不覆盖后改价）")
def resume_latest(body: dict[str, Any] | None = Body(None)):
    oid = (body or {}).get("order_id")
    return orchestrator.resume(oid)


@app.post("/recover", tags=["50-重启续办"], include_in_schema=False)
def recover_alias(body: dict | None = Body(None)):
    return orchestrator.resume((body or {}).get("order_id"))


@app.post("/orders/{order_id}/resume", tags=["50-重启续办"], summary="按原单号续办")
def resume_by_id(order_id: str, body: dict | None = Body(None)):
    return orchestrator.resume(order_id)


@app.post("/resume/{order_id}", tags=["50-重启续办"], include_in_schema=False)
def resume_path_alias(order_id: str, body: dict | None = Body(None)):
    return orchestrator.resume(order_id)


@app.post("/repair", tags=["50-重启续办"], include_in_schema=False)
def repair_alias(body: dict[str, Any] | None = Body(None)):
    return orchestrator.resume((body or {}).get("order_id"))


@app.post("/orders/{order_id}/repair", tags=["50-重启续办"], include_in_schema=False)
def repair_by_order_alias(order_id: str, body: dict | None = Body(None)):
    return orchestrator.resume(order_id)


@app.post("/orders/{order_id}/apply", tags=["50-重启续办"], include_in_schema=False)
def apply_by_order_alias(order_id: str, body: dict | None = Body(None)):
    return orchestrator.resume(order_id)


@app.post("/confirm", tags=["60-中心确认"], summary="中心确认补写（默认最新单）；确认且无其他改动后收银恢复门店")
def confirm_latest(body: dict | None = Body(None)):
    return orchestrator.confirm_order((body or {}).get("order_id"))


@app.post("/orders/{order_id}/confirm", tags=["60-中心确认"], summary="中心确认指定单的补写")
def confirm_by_id(order_id: str, body: dict | None = Body(None)):
    return orchestrator.confirm_order(order_id)


# ---------------------------------------------------------------- drills
@app.post("/drill/lost-ack", tags=["70-故障演练"], summary="演练：门店独立提交补写后确认丢失（不自动通知中心）")
def drill_lost_ack(body: dict[str, Any] | None = Body(None)):
    body = body or {}
    return orchestrator.drill_lost_ack(body.get("order_id"), body.get("product_id"))


@app.post("/drill/fail-next-order", tags=["70-故障演练"], summary="让中心下一次发单失败一次（验证保留原单及名单）")
def drill_fail_order():
    if settings.role != "central":
        return peer._request("POST", f"{settings.central_url}/drill/fail-next-order", side="central")
    orders.arm_fail_next_order(db)
    return {"ok": True, "armed": True, "role": "central", "message": "下一次发单将失败一次，且原单/名单保留"}


# ---------------------------------------------------------------- recycle (本库流水回收)
@app.post("/recycle/jobs", tags=["90-流水回收"], summary="受理本库流水回收作业：保留最近 keep_recent(0..64) 条已提交流水")
def recycle_start(body: dict[str, Any] = Body(default={"keep_recent": 0})):
    keep = body.get("keep_recent", body.get("retain", body.get("keep", 0)))
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "error": "bad_keep_recent",
                                                       "detail": f"keep_recent 必须是 0..{KEEP_RECENT_MAX} 的整数"})
    return recycle.start_job(db, keep)


@app.get("/recycle/jobs", tags=["90-流水回收"], summary="本库回收作业列表（含运行中作业与进度）")
def recycle_jobs(limit: int = Query(50, ge=1, le=500)):
    return recycle.list_jobs(db, limit)


@app.get("/recycle/jobs/{job_id}", tags=["90-流水回收"], summary="按回收号查作业进度（重启续回用）")
def recycle_job_get(job_id: str):
    return recycle.get_job(db, job_id)


@app.post("/recycle/jobs/{job_id}/advance", tags=["90-流水回收"],
          summary="推进一个回收步（单事务；每步逐行访问≤64，返回实访问条数与进度；失败可凭原号重试）")
def recycle_job_advance(job_id: str):
    return recycle.advance_job(db, job_id)


@app.post("/recycle/advance", tags=["90-流水回收"], summary="推进当前运行中的回收作业（无 id 便捷入口）")
def recycle_advance_active():
    jobs = recycle.list_jobs(db, 1)
    running = jobs.get("running_job_ids") or []
    if not running:
        return JSONResponse(status_code=404, content={"ok": False, "error": "no_running_recycle_job",
                                                       "message": "本库没有进行中的回收作业"})
    return recycle.advance_job(db, running[0])


@app.post("/recycle", tags=["90-流水回收"], summary="受理并立即推进一步（等价 start + advance；body {keep_recent:0..64}）")
def recycle_start_and_step(body: dict[str, Any] = Body(default={"keep_recent": 0})):
    keep = body.get("keep_recent", body.get("retain", body.get("keep", 0)))
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "error": "bad_keep_recent",
                                                       "detail": f"keep_recent 必须是 0..{KEEP_RECENT_MAX} 的整数"})
    job = recycle.start_job(db, keep)
    job["first_step"] = recycle.advance_job(db, job["job_id"])
    return job


@app.get("/recycle/archive", tags=["90-流水回收"], summary="查已回收流水的完整归档（逐行复制留档）")
def recycle_archive(
    limit: int = Query(100, ge=1, le=1000),
    seq_from: int | None = Query(default=None),
    seq_to: int | None = Query(default=None),
):
    return recycle.archive_list(db, limit, seq_from, seq_to)


@app.post("/recycle/drill/fail-next-step", tags=["90-流水回收"],
          summary="故障演练：让下一次 advance 在提交前失败一次（验证单步回滚、凭原号续推）")
def recycle_drill_fail_step():
    return recycle.arm_fail_next_step(db)


@app.post("/admin/checkpoint", tags=["90-系统"], summary="合并本库 WAL（观测 freelist 页复用用，不计入回收预算）")
def admin_checkpoint():
    return recycle.checkpoint(db)


# ---------------------------------------------------------------- cashier
@app.get("/cashier", tags=["80-收银对单"], summary="收银对单：待处理商品查中心，其余查门店，标明来源")
def cashier_get(
    ids: str | None = Query(default=None, description="逗号分隔；留空则取当前单名单"),
    product_ids: str | None = Query(default=None, description="ids 的别名"),
):
    raw = ids or product_ids
    id_list = [int(x) for x in raw.replace(" ", "").split(",") if x] if raw else None
    return orchestrator.cashier(id_list)


@app.get("/cashier/item/{product_id}", tags=["80-收银对单"], summary="单个商品的收银口径与来源")
def cashier_one(product_id: int = Path(..., ge=1, le=PRODUCT_MAX)):
    return orchestrator.cashier([product_id])


@app.get("/cashier/sheet", tags=["80-收银对单"], summary="当前对单：无 ids 时返回挂起名单并标明来源")
def cashier_sheet():
    return orchestrator.cashier(None)


@app.get("/cashier/check", tags=["80-收银对单"], summary="/cashier 别名")
def cashier_check_get(ids: str | None = Query(None), product_ids: str | None = Query(None)):
    return cashier_get(ids, product_ids)


@app.get("/cashier/prices", tags=["80-收银对单"], include_in_schema=False)
def cashier_prices(ids: str | None = Query(None)):
    return cashier_get(ids)


@app.get("/api/cashier", tags=["80-收银对单"], include_in_schema=False)
def api_cashier(ids: str | None = Query(None)):
    return cashier_get(ids)


@app.get("/checkout", tags=["80-收银对单"], include_in_schema=False)
def checkout_alias(ids: str | None = Query(None), product_ids: str | None = Query(None)):
    return cashier_get(ids, product_ids)


@app.post("/cashier/check", tags=["80-收银对单"], summary="POST 版收银对单，body {ids:[...]}")
def cashier_check_post(body: dict[str, Any] = Body(default={})):
    raw = body.get("ids") or body.get("product_ids") or []
    if isinstance(raw, str):
        raw = [int(x) for x in raw.split(",") if x]
    return orchestrator.cashier([int(x) for x in raw])


# ---------------------------------------------------------------- side-prefixed read aliases
@app.get("/store/products/{product_id}/actual", tags=["95-来源直查别名"], summary="查门店实价及版本（任意节点可调，自动路由）")
def store_actual_prefixed(product_id: int = Path(..., ge=1, le=PRODUCT_MAX)):
    if settings.role == "store":
        return service.actual_product(db, product_id)
    return peer.actual_product(settings.store_url, "store", product_id)


@app.get("/store/products/{product_id}", tags=["95-来源直查别名"], include_in_schema=False)
def store_get_prefixed(product_id: int):
    return store_actual_prefixed(product_id)


@app.get("/central/products/{product_id}/actual", tags=["95-来源直查别名"], summary="查中心实价及版本（任意节点可调）")
def central_actual_prefixed(product_id: int = Path(..., ge=1, le=PRODUCT_MAX)):
    if settings.role == "central":
        return service.actual_product(db, product_id)
    return peer.actual_product(settings.central_url, "central", product_id)
