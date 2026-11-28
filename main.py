"""本地免 Docker 启动入口。

    python main.py            # 同时起 central:8000 与 store:8001，数据在 ./data
    python main.py central    # 只起一个角色（端口取 $PORT，central 默认 8000）
    ROLE=store uvicorn main:app --port 8001   # 也可被 uvicorn 直接加载

Docker compose 走的是 `uvicorn app.main:app`，与此文件互不影响。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# 供 `uvicorn main:app` 加载；角色由外部 ROLE 决定（默认 central）
os.environ.setdefault("DATA_DIR", str(ROOT / "data"))
from app.main import app  # noqa: E402,F401  (uvicorn main:app 使用)


def _child_env(role: str, port: int) -> dict[str, str]:
    env = {**os.environ}
    env["ROLE"] = role
    env["DATA_DIR"] = str(ROOT / "data" / role)
    env["CENTRAL_URL"] = env.get("CENTRAL_URL", "http://127.0.0.1:8000")
    env["STORE_URL"] = env.get("STORE_URL", "http://127.0.0.1:8001")
    env["SELF_URL"] = f"http://127.0.0.1:{port}"
    return env


def _spawn(role: str, port: int) -> subprocess.Popen:
    log_dir = ROOT / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / f"{role}.log", "ab", buffering=0)
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", str(port)],
        cwd=str(ROOT),
        env=_child_env(role, port),
        stdout=log,
        stderr=subprocess.STDOUT,
        preexec_fn=os.setsid if os.name == "posix" else None,
    )


def main() -> None:
    arg = sys.argv[1].lower() if len(sys.argv) > 1 else "both"
    if arg in ("central", "store"):
        default_port = 8000 if arg == "central" else 8001
        port = int(os.environ.get("PORT", default_port))
        os.execve(
            sys.executable,
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", str(port)],
            _child_env(arg, port),
        )
        return

    procs = {
        "central": _spawn("central", 8000),
        "store": _spawn("store", 8001),
    }
    print("central: http://127.0.0.1:8000/docs   (console /ui)")
    print("store  : http://127.0.0.1:8001/docs   (console /ui)")
    stopping = False
    try:
        while True:
            for name, p in list(procs.items()):
                code = p.poll()
                if code is not None and not stopping:
                    print(f"[warn] {name} exited code={code}; shutting down")
                    raise KeyboardInterrupt
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stopping = True
        for p in procs.values():
            if p.poll() is None:
                try:
                    if os.name == "posix":
                        os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                    else:
                        p.terminate()
                except (ProcessLookupError, PermissionError):
                    p.terminate()
        deadline = time.time() + 8
        for p in procs.values():
            remain = max(0.1, deadline - time.time())
            try:
                p.wait(timeout=remain)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    p.kill()


if __name__ == "__main__":
    main()
