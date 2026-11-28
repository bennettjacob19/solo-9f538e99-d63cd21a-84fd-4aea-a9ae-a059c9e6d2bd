"""Shared parsing / serialization helpers."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from .config import PRODUCT_MAX, PRODUCT_MIN


def to_price_cents(value: Any) -> int:
    """把元为单位的价格（数字或字符串）转成整数分。也接受 price_cents 直传。"""
    if value is None or value == "":
        raise ValueError("price is required")
    if isinstance(value, bool):
        raise ValueError("invalid price")
    if isinstance(value, int):
        # 整数按“元”处理，例如 99 -> 9900 分
        d = Decimal(value)
    elif isinstance(value, float):
        d = Decimal(str(value))
    else:
        try:
            d = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"invalid price: {value!r}") from exc
    if d < 0:
        raise ValueError("price must be non-negative")
    return int((d * 100).quantize(Decimal("1")))


def cents_to_float(cents: int | None) -> float | None:
    if cents is None:
        return None
    return round(cents / 100.0, 2)


def validate_product_id(product_id: int) -> None:
    if not isinstance(product_id, int) or product_id < PRODUCT_MIN or product_id > PRODUCT_MAX:
        raise ValueError(f"product_id must be in [{PRODUCT_MIN},{PRODUCT_MAX}], got {product_id!r}")


def pick(payload: dict[str, Any] | None, *names: str) -> Any:
    if not payload:
        return None
    for name in names:
        if name in payload and payload[name] is not None:
            return payload[name]
    return None


def truthy(v: Any) -> bool:
    return str(v).strip().lower() in {"1", "true", "yes", "on", "y"}


def normalize_target(raw: Any, payload: dict[str, Any] | None = None) -> str:
    """返回 local | central | store | both（绝对目标）。

    默认 local：请求打到哪个服务就写哪个库，因此直接调中心 /docs 的改价
    天然就是“只写中心一边”，可模拟漏同步。也可用 side/target=both 双写。
    """
    p = payload or {}
    if truthy(pick(p, "central_only", "only_central")):
        return "central"
    if truthy(pick(p, "store_only", "only_store", "shop_only")):
        return "store"
    if truthy(pick(p, "both", "write_both", "all_sides", "dual_write")):
        return "both"
    v = raw or pick(p, "target", "side", "write_to", "destination", "write_side", "on")
    if v is None:
        return "local"
    v = str(v).strip().lower()
    aliases = {
        "": "local",
        "local": "local",
        "self": "local",
        "this": "local",
        "current": "local",
        "central": "central",
        "center": "central",
        "zhongxin": "central",
        "store": "store",
        "shop": "store",
        "menidian": "store",
        "both": "both",
        "all": "both",
        "dual": "both",
        "two": "both",
        "double": "both",
    }
    return aliases.get(v, "local" if v in ("none",) else v if v in ("central", "store", "both") else "local")


def product_to_dict(row: Any, *, side: str | None = None) -> dict[str, Any]:
    if row is None:
        data: dict[str, Any] = {
            "exists": False,
            "id": None,
            "product_id": None,
            "price": None,
            "price_cents": None,
            "status": "absent",
            "version": 0,
        }
    else:
        cents = row["price_cents"]
        status = row["status"]
        data = {
            "exists": True,
            "id": row["id"],
            "product_id": row["id"],
            "price": cents_to_float(cents),
            "price_yuan": cents_to_float(cents),
            "price_text": f"{(cents or 0) / 100:.2f}",
            "price_cents": cents,
            "status": status,
            "on_sale": status == "on_sale",
            "delisted": status == "delisted",
            "version": int(row["version"]),
            "updated_seq": int(row["updated_seq"]),
            "updated_at": row["updated_at"],
            "origin": row["origin"],
            "order_id": row["order_id"],
        }
    if side:
        data["side"] = side
        data["source"] = "central" if side in ("central", "center") else "store"
        data["source_side"] = data["source"]
        data["source_label"] = "中心" if data["source"] == "central" else "门店"
    return data
