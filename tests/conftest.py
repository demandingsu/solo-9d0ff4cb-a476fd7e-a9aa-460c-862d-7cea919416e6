"""pytest 公共夹具：每个测试一个临时 SQLite 库 + FastAPI TestClient。"""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app


@pytest.fixture()
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "festival-test.db"
    monkeypatch.setattr(config, "DB_PATH", str(path))
    # db 模块通过 `from . import config` 引用同一模块对象，属性修改即刻生效。
    return path


@pytest.fixture()
def client(db_path: Path) -> TestClient:
    # 显式播种；不进入 TestClient 上下文，避免 lifespan 按环境默认值重复播种。
    db.init_db(db_path, seed=True)
    return TestClient(app)


@pytest.fixture()
def empty_client(db_path: Path) -> TestClient:
    db.init_db(db_path, seed=False)
    return TestClient(app)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def live_server(db_path: Path):
    """在后台线程启动真实 uvicorn（真实 HTTP + 线程池），用于交错压测。"""
    import uvicorn

    db.init_db(db_path, seed=True)
    port = _free_port()
    config_obj = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config_obj)
    thread = threading.Thread(target=server.run, name="uvicorn-test", daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 20
    import httpx

    while time.time() < deadline:
        try:
            r = httpx.get(base + "/api/health", timeout=1)
            if r.status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError("live uvicorn did not become ready")

    yield base

    server.should_exit = True
    thread.join(timeout=10)
