"""Runtime configuration (environment variables, with local-friendly defaults)."""
from __future__ import annotations

import os
from pathlib import Path

PRODUCT_MIN = 1
PRODUCT_MAX = 4096
MAX_DIFFERENCES = 3          # 差异不超过 3 处才允许自动发单
DIGEST_READ_BUDGET = 512     # 两边摘要读取合计最多 512 条（查空也算）
MAX_DIGEST_WRITES_PER_CHANGE = 16  # 改动一个商品，每边最多写 16 条
KEEP_RECENT_MAX = 64         # 流水回收：开工时最多保留最近 64 条已提交流水
STEP_ACCESS_BUDGET = 64      # 回收受理/每步逐行访问（读+复制+删）最多 64 条


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


class Settings:
    def __init__(self) -> None:
        self.role = os.getenv("ROLE", "central").strip().lower()
        if self.role in ("center",):
            self.role = "central"
        if self.role not in ("central", "store"):
            # 单机双服务启动时由子进程显式指定；异常值一律按 central 处理
            self.role = "central"

        data_dir = os.getenv("DATA_DIR", os.path.join(os.getcwd(), "data"))
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = str(self.data_dir / f"{self.role}.db")

        self.central_url = os.getenv("CENTRAL_URL", "http://127.0.0.1:8000").rstrip("/")
        self.store_url = os.getenv("STORE_URL", "http://127.0.0.1:8001").rstrip("/")
        self.self_url = os.getenv("SELF_URL", "").rstrip("/") or (
            self.central_url if self.role == "central" else self.store_url
        )

        self.allow_reset = _bool("ALLOW_RESET", True)
        self.snapshot_ttl_seconds = float(os.getenv("SNAPSHOT_TTL", "300"))
        self.peer_timeout = float(os.getenv("PEER_TIMEOUT", "20"))

    def peer_url(self, side: str) -> str:
        side = "central" if side in ("central", "center") else "store"
        return self.central_url if side == "central" else self.store_url


settings = Settings()
