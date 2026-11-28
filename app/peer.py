"""Thin synchronous HTTP client for central <-> store calls."""
from __future__ import annotations

import time
from typing import Any

import httpx

from .config import settings

_client: httpx.Client | None = None


def client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=settings.peer_timeout)
    return _client


class PeerError(RuntimeError):
    def __init__(self, side: str, status_code: int | None, body: Any) -> None:
        super().__init__(f"peer {side} error status={status_code}: {body}")
        self.side = side
        self.status_code = status_code
        self.body = body


def _request(method: str, url: str, *, side: str, retries: int = 2, **kwargs: Any) -> Any:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = client().request(method, url, **kwargs)
            if resp.status_code >= 400:
                try:
                    body = resp.json()
                except Exception:
                    body = resp.text
                raise PeerError(side, resp.status_code, body)
            if resp.headers.get("content-type", "").startswith("application/json"):
                return resp.json()
            return resp.text
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
            continue
    raise PeerError(side, None, f"unreachable {url}: {last_exc}")


# ---------- snapshots / digests ----------
def open_snapshot(base_url: str, side: str) -> dict[str, Any]:
    return _request("POST", f"{base_url}/internal/snapshots", side=side)


def snapshot_batch(
    base_url: str, side: str, snapshot_id: str, keys: list[dict[str, Any]]
) -> dict[str, Any]:
    return _request(
        "POST",
        f"{base_url}/internal/snapshots/{snapshot_id}/batch",
        side=side,
        json={"keys": keys},
    )


def close_snapshot(base_url: str, side: str, snapshot_id: str) -> None:
    try:
        _request("POST", f"{base_url}/internal/snapshots/{snapshot_id}/close", side=side, retries=0)
    except PeerError:
        pass


# ---------- products / versions ----------
def products_batch(base_url: str, side: str, ids: list[int]) -> dict[str, Any]:
    return _request("POST", f"{base_url}/internal/products/batch", side=side, json={"ids": ids})


def actual_product(base_url: str, side: str, product_id: int) -> dict[str, Any]:
    return _request("GET", f"{base_url}/internal/products/{product_id}", side=side)


def freshness(base_url: str, side: str, since_user_seq: int) -> dict[str, Any]:
    return _request(
        "GET",
        f"{base_url}/internal/freshness",
        side=side,
        params={"since_user_seq": since_user_seq},
    )


def internal_write(base_url: str, side: str, product_id: int, spec: dict[str, Any]) -> dict[str, Any]:
    return _request(
        "POST", f"{base_url}/internal/products/{product_id}/write", side=side, json=spec
    )


# ---------- repair ----------
def repair_apply(base_url: str, side: str, payload: dict[str, Any]) -> dict[str, Any]:
    return _request("POST", f"{base_url}/internal/repair/apply", side=side, json=payload)


def repair_ledger(base_url: str, side: str, order_id: str) -> dict[str, Any]:
    return _request("GET", f"{base_url}/internal/repair/{order_id}", side=side)


# ---------- orders ----------
def active_order(base_url: str, side: str) -> dict[str, Any]:
    return _request("GET", f"{base_url}/internal/active-order", side=side)


def get_order(base_url: str, side: str, order_id: str) -> dict[str, Any]:
    return _request("GET", f"{base_url}/internal/orders/{order_id}", side=side)
