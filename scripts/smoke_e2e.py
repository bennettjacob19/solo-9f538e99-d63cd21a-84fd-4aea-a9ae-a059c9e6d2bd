#!/usr/bin/env python3
"""端到端冒烟/验收脚本：逐条对应任务描述里的规则。

用法：
    python3 scripts/smoke_e2e.py
环境：
    CENTRAL_URL=http://127.0.0.1:8000
    STORE_URL=http://127.0.0.1:8001
    DATA_ROOT=/tmp/gsb_e2e      # 供重启脚本定位 pid/数据
    RESTART=1                   # 是否演练真实重启（默认 1）
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

CENTRAL = os.getenv("CENTRAL_URL", "http://127.0.0.1:8000").rstrip("/")
STORE = os.getenv("STORE_URL", "http://127.0.0.1:8001").rstrip("/")
DATA_ROOT = os.getenv("DATA_ROOT", "/tmp/gsb_e2e")
DO_RESTART = os.getenv("RESTART", "1") == "1"
ROOT = Path(__file__).resolve().parent.parent

failures: list[str] = []
passes = 0
max_reads_seen = 0


def check(name: str, cond: bool, extra: object = "") -> None:
    global passes
    if cond:
        passes += 1
        print(f"  \033[32mPASS\033[0m {name}")
    else:
        failures.append(f"{name} :: {extra}")
        print(f"  \033[31mFAIL\033[0m {name} :: {extra}")


def show_reads(tag: str, r: dict) -> None:
    global max_reads_seen
    n = r.get("reads_total", r.get("read_count", -1))
    max_reads_seen = max(max_reads_seen, int(n if isinstance(n, int) else 0))
    print(f"  [reads:{tag}] total={r.get('reads_total')} central={r.get('central_reads')} "
          f"store={r.get('store_reads')} empty={r.get('empty_reads')} diffs={r.get('diff_count')}")


def wait_health(timeout_s: float = 40.0) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            a = httpx.get(f"{CENTRAL}/health", timeout=1.5)
            b = httpx.get(f"{STORE}/health", timeout=1.5)
            if a.status_code == 200 and b.status_code == 200:
                return
            last = (a.status_code, b.status_code)
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.4)
    raise RuntimeError(f"services not healthy: {last}")


def restart(target: str) -> None:
    print(f"\n=== restart {target} (DATA_ROOT={DATA_ROOT}) ===")
    env = {**os.environ, "DATA_ROOT": DATA_ROOT}
    out = subprocess.run(
        ["bash", str(ROOT / "scripts" / "dev_services.sh"), "restart", target],
        env=env, capture_output=True, text=True, timeout=60,
    )
    print(out.stdout.strip())
    if out.returncode != 0:
        print(out.stderr)
    wait_health()


def reset_all() -> None:
    httpx.post(f"{CENTRAL}/admin/reset", timeout=10)
    httpx.post(f"{STORE}/admin/reset", timeout=10)


def seed_drift(pid: int, old: str, new: str) -> None:
    # 门店旧价 + 中心新价，各自只写一边
    r1 = httpx.post(f"{STORE}/products/{pid}/price", json={"price": old}, timeout=10)
    r2 = httpx.post(f"{CENTRAL}/products/{pid}/price", json={"price": new}, timeout=10)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)


# ---------------------------------------------------------------- tests
def test_write_amplification_and_range() -> None:
    print("\n[1] 商品号范围 + 单商品写放大 <=16")
    reset_all()
    r0 = httpx.get(f"{CENTRAL}/products/0", timeout=10)
    r4097 = httpx.get(f"{CENTRAL}/products/4097", timeout=10)
    check("id=0 被拒(422/400)", r0.status_code in (400, 422), r0.status_code)
    check("id=4097 被拒(422/400)", r4097.status_code in (400, 422), r4097.status_code)

    r = httpx.post(f"{CENTRAL}/products/101/price", json={"price": 24.5, "side": "central"}, timeout=10)
    check("中心改价 200", r.status_code == 200, r.text[:300])
    d = r.json()
    check("摘要写=4 条", d.get("digest_writes") == 4, d.get("write_stats"))
    total_writes = int(d.get("row_writes") or d.get("rows_written") or d.get("write_count") or 99)
    check("单商品总行写 <=16", total_writes <= 16, d.get("write_stats"))
    check("within_digest_limit", d.get("within_digest_limit") is True, d.get("within_digest_limit"))

    rs = httpx.post(f"{STORE}/products/101/price", json={"price": 19.9}, timeout=10).json()
    check("门店侧摘要写=4", rs.get("digest_writes") == 4, rs.get("write_stats"))
    store_writes = int(rs.get("row_writes") or rs.get("rows_written") or rs.get("write_count") or 99)
    check("门店侧总行写<=16", store_writes <= 16, rs.get("write_stats"))

    ca = httpx.get(f"{CENTRAL}/products/101/actual", timeout=10).json()
    sa = httpx.get(f"{STORE}/products/101/actual", timeout=10).json()
    check("中心实价 24.5/版本1", ca["price_cents"] == 2450 and ca["version"] == 1, ca)
    check("门店实价 19.9/版本1", sa["price_cents"] == 1990 and sa["version"] == 1, sa)


def test_empty_reconcile_reads_two() -> None:
    print("\n[2] 空库核对：根摘要相同，实读 2 条")
    reset_all()
    r = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=20).json()
    show_reads("empty", r)
    check("0 差异一致", r.get("consistent") is True and r.get("diff_count") == 0, r)
    check("合计实读=2", r.get("reads_total") == 2, r.get("reads_total"))
    check("读数 <=512", r.get("reads_total", 999) <= 512)


def test_happy_path_cashier_sync_restore() -> None:
    print("\n[3] <=3 差异发单 + 收银来源 + 干净补同步恢复门店")
    reset_all()
    seed_drift(201, "10.00", "11.00")
    seed_drift(202, "20.00", "22.00")
    r = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=30)
    check("reconcile 200", r.status_code == 200, r.text[:400])
    rec = r.json()
    show_reads("2diffs", rec)
    check("找到 2 处", rec.get("diff_count") == 2, rec.get("diff_count"))
    check("已发单", rec.get("issued") is True and rec.get("order", {}).get("id"), rec)
    check("实读数<=512", rec.get("reads_total", 999) <= 512, rec.get("reads_total"))
    oid = rec["order"]["id"]
    check("名单=[201,202]", rec["order"]["product_ids"] == [201, 202], rec["order"]["product_ids"])

    # 收银：201/202 查中心，203 查门店；从中心端口和门店端口各验一次
    for base, tag in ((CENTRAL, "central-port"), (STORE, "store-port")):
        c = httpx.get(f"{base}/cashier", params={"ids": "201,202,203"}, timeout=15).json()
        by = {i["product_id"]: i for i in c["items"]}
        check(f"[{tag}] 201 来源中心+待处理", by[201]["source"] == "central" and by[201]["pending"] is True, by[201])
        check(f"[{tag}] 203 来源门店", by[203]["source"] == "store" and by[203]["pending"] is False, by[203])
        check(f"[{tag}] 标明中文来源", by[201].get("source_label") == "中心" and by[203].get("source_label") == "门店")

    s = httpx.post(f"{CENTRAL}/sync", json={}, timeout=30).json()
    check("补同步成功", s.get("synced") is True, s)
    check("收银恢复门店", s.get("restored") is True and s.get("cashier_source") == "store", s)
    sa1 = httpx.get(f"{STORE}/products/201/actual", timeout=10).json()
    sa2 = httpx.get(f"{STORE}/products/202/actual", timeout=10).json()
    check("门店201已补成11.00", sa1["price_cents"] == 1100, sa1)
    check("门店202已补成22.00", sa2["price_cents"] == 2200, sa2)
    v1, v2 = sa1["version"], sa2["version"]

    c = httpx.get(f"{CENTRAL}/cashier", params={"ids": "201,202"}, timeout=15).json()
    check("恢复后收银全查门店", all(i["source"] == "store" for i in c["items"]), c)

    # 再次续办：幂等不重复写，版本不变
    r2 = httpx.post(f"{CENTRAL}/orders/{oid}/resume", json={}, timeout=30).json()
    check("二次续办仍完成", r2.get("restored") is True, r2)
    sa1b = httpx.get(f"{STORE}/products/201/actual", timeout=10).json()
    check("同单同商品不重复写(版本不变)", sa1b["version"] == v1, (v1, sa1b["version"]))


def test_skip_when_changed_after_issue() -> None:
    print("\n[4] 发单后任一边另有改动 -> 补同步跳过")
    reset_all()
    seed_drift(250, "9.9", "19.9")
    oid = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=20).json()["order"]["id"]
    httpx.post(f"{CENTRAL}/products/250/price", json={"price": 25.0}, timeout=10)  # 中心另有改动
    s = httpx.post(f"{CENTRAL}/sync", json={}, timeout=20).json()
    check("skipped=true", s.get("skipped") is True and s.get("synced") is False, s)
    check("指明 central 改动方", "central" in s.get("changed_sides", []), s.get("changed_sides"))
    sa = httpx.get(f"{STORE}/products/250/actual", timeout=10).json()
    check("跳过 -> 门店旧价未动", sa["price_cents"] == 990, sa)
    o = httpx.get(f"{CENTRAL}/orders/{oid}", timeout=10).json()
    check("原单仍在且 pending", o["id"] == oid and o["status"] == "pending", o.get("status"))


def test_too_many_and_issue_failure_keep_order() -> None:
    print("\n[5] 差异>3 报错保留原单；发单失败同样保留原单名单")
    reset_all()
    seed_drift(1, "1.0", "2.0")
    o1 = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=20).json()["order"]["id"]
    for pid in (2, 3, 4, 5):
        seed_drift(pid, "1.0", "2.0")
    r = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=30)
    check(">3 返回 4xx", r.status_code == 400, r.status_code)
    body = r.json()
    show_reads("many", body)
    check("错误码 too_many_differences", body.get("error") == "too_many_differences", body.get("error"))
    check("报错时读数仍<=512", int(body.get("reads_total", 999)) <= 512, body.get("reads_total"))
    cur = httpx.get(f"{CENTRAL}/orders/latest", timeout=10).json()
    check("原单仍是 O1", cur["id"] == o1 and cur["product_ids"] == [1], cur.get("product_ids"))

    # 发单失败演练
    reset_all()
    seed_drift(11, "1.0", "2.0")
    seed_drift(12, "1.0", "3.0")
    ob = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=20).json()["order"]["id"]
    arm = httpx.post(f"{CENTRAL}/drill/fail-next-order", json={}, timeout=10)
    check("故障开关已武装", arm.status_code == 200 and arm.json().get("armed") is True, arm.text)
    seed_drift(13, "1.0", "4.0")  # 当前差异恰好 3 处，能走到发单事务
    r = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=30)
    check("发单失败返回 5xx/4xx", r.status_code >= 400, r.status_code)
    cur = httpx.get(f"{CENTRAL}/orders/latest", timeout=10).json()
    check("发单失败后原单 OB 与两人名单保留", cur["id"] == ob and cur["product_ids"] == [11, 12], cur.get("product_ids"))


def test_lost_ack_restart_resume_no_overwrite() -> None:
    print("\n[6] 丢确认演练 + 双重启 + 原单续办 + 只补一次 + 不覆盖后改价")
    reset_all()
    seed_drift(301, "50.00", "59.90")
    seed_drift(302, "60.00", "69.90")
    rec = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=30).json()
    oid = rec["order"]["id"]
    check("发出含301/302的单", rec["order"]["product_ids"] == [301, 302], rec["order"]["product_ids"])

    d = httpx.post(f"{CENTRAL}/drill/lost-ack", json={"order_id": oid, "product_id": 301}, timeout=30)
    check("丢确认演练 200", d.status_code == 200, d.text[:400])
    dd = d.json()
    check("门店提交结果=applied", (dd.get("store_commit_receipt") or {}).get("outcome") == "applied", dd)

    sa = httpx.get(f"{STORE}/products/301/actual", timeout=10).json()
    check("直查门店实价=59.9", sa["price_cents"] == 5990, sa)
    check("直查门店版本=2", sa["version"] == 2, sa.get("version"))
    # 前缀别名（走中心端口代理到门店）
    alias = httpx.get(f"{CENTRAL}/store/products/301/actual", timeout=10).json()
    check("/store 前缀别名可取门店实价", alias.get("price_cents") == 5990, alias)

    co = httpx.get(f"{CENTRAL}/orders/{oid}", timeout=10).json()
    check("中心单据仍 pending/未确认", co["status"] == "pending" and co["confirmed"] is False,
          (co.get("status"), co.get("confirmed")))
    calias = httpx.get(f"{STORE}/central/orders/latest", timeout=10)
    check("门店端口 /central/orders/latest 可查中心状态", calias.status_code == 200 and calias.json().get("id") == oid,
          calias.text[:200])

    # 发单之后的“后改价格”
    httpx.post(f"{STORE}/products/301/price", json={"price": 88.0}, timeout=10)   # v2->v3
    httpx.post(f"{STORE}/products/302/price", json={"price": 77.0}, timeout=10)   # v1->v2

    if DO_RESTART:
        restart("all")

    co2 = httpx.get(f"{CENTRAL}/orders/{oid}", timeout=10).json()
    check("重启后原单与已提交状态仍在", co2["id"] == oid and co2["status"] == "pending", co2.get("status"))
    ledger = httpx.get(f"{STORE}/internal/repair/{oid}", timeout=10).json()
    check("重启后门店幂等台账保留301", any(e["product_id"] == 301 for e in ledger["entries"]), ledger)

    rs = httpx.post(f"{CENTRAL}/orders/{oid}/resume", json={}, timeout=40).json()
    unresolved = [int(x) for x in rs.get("unresolved_product_ids", [])]
    check("302 条件版本不符 -> conflict", 302 in unresolved, unresolved)
    check("续办未恢复(仍有冲突)", rs.get("restored") is False, rs.get("restored"))

    a301 = httpx.get(f"{STORE}/products/301/actual", timeout=10).json()
    a302 = httpx.get(f"{STORE}/products/302/actual", timeout=10).json()
    check("301 后改价88被保留(台账命中不重写)", a301["price_cents"] == 8800 and a301["version"] == 3,
          (a301["price_cents"], a301["version"]))
    check("302 后改价77未被覆盖", a302["price_cents"] == 7700, a302)

    v301, v302 = a301["version"], a302["version"]
    rs2 = httpx.post(f"{CENTRAL}/orders/{oid}/resume", json={}, timeout=40).json()
    a301b = httpx.get(f"{STORE}/products/301/actual", timeout=10).json()
    a302b = httpx.get(f"{STORE}/products/302/actual", timeout=10).json()
    check("再次续办版本不变(只补一次)", a301b["version"] == v301 and a302b["version"] == v302,
          (v301, a301b["version"], v302, a302b["version"]))

    cap = httpx.get(f"{CENTRAL}/cashier", params={"ids": "301,302"}, timeout=15).json()
    check("未恢复前收银仍查中心", all(i["source"] == "central" for i in cap["items"]), cap)

    # 重新核对 -> 新单替换；干净补同步 -> 恢复
    rec2 = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=30).json()
    check("再次核对仍为2处", rec2.get("diff_count") == 2, rec2.get("diff_count"))
    new_oid = rec2["order"]["id"]
    check("新单替换原单(单号不同)", new_oid != oid, (new_oid, oid))
    old = httpx.get(f"{CENTRAL}/orders/{oid}", timeout=10)
    check("原单仍可按号查询", old.status_code == 200)
    sy = httpx.post(f"{CENTRAL}/sync", json={}, timeout=40).json()
    check("新单干净补同步后恢复", sy.get("restored") is True, sy)
    a301c = httpx.get(f"{STORE}/products/301/actual", timeout=10).json()
    check("301 最终对齐中心59.9", a301c["price_cents"] == 5990, a301c)


def test_massive_divergence_budget() -> None:
    print("\n[7] 大量差异下快速中止且读数 <=512（直接用应用层灌 4096 商品）")
    reset_all()
    env = {**os.environ, "DATA_DIR": f"{DATA_ROOT}/central", "ROLE": "central",
           "PYTHONPATH": str(ROOT)}
    code = (
        "from app.db import db\n"
        "from app.service import apply_user_mutation\n"
        "for i in range(1, 4097):\n"
        "    apply_user_mutation(db, i, 'price', price=f'{(i % 900) + 1}.99')\n"
        "print('seeded 4096')\n"
    )
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=180)
    check("灌入4096商品成功", p.returncode == 0, p.stderr[-800:])
    if p.returncode == 0:
        print("   ", p.stdout.strip())
    r = httpx.post(f"{CENTRAL}/reconcile", json={}, timeout=60)
    check("大差异返回4xx", r.status_code == 400, r.status_code)
    b = r.json()
    show_reads("massive", b)
    check("大差异读数<=512", int(b.get("reads_total", 100000)) <= 512, b.get("reads_total"))
    check("empty 读数也被统计", "empty_reads" in b and "reads_total" in b)


def main() -> int:
    wait_health()
    test_write_amplification_and_range()
    test_empty_reconcile_reads_two()
    test_happy_path_cashier_sync_restore()
    test_skip_when_changed_after_issue()
    test_too_many_and_issue_failure_keep_order()
    test_lost_ack_restart_resume_no_overwrite()
    test_massive_divergence_budget()

    print("\n" + "=" * 68)
    print(f"PASS={passes}  FAIL={len(failures)}  max_reads_seen={max_reads_seen} (budget 512)")
    if failures:
        print("失败项：")
        for f in failures:
            print(" -", f)
        return 1
    print("全部冒烟断言通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
