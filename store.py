"""使 `uvicorn store:app --port 8001` 成为可能的便捷入口。"""
import os

os.environ.setdefault("ROLE", "store")
os.environ.setdefault("CENTRAL_URL", "http://127.0.0.1:8000")
os.environ.setdefault("STORE_URL", "http://127.0.0.1:8001")

from app.main import app  # noqa: E402,F401
