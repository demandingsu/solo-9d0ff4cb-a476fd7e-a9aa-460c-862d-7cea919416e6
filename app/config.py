"""运行配置：全部可经环境变量覆盖（Docker Compose 会注入）。"""

from __future__ import annotations

import os
from pathlib import Path


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value is not None and value != "" else default


# SQLite 数据库文件路径。容器内挂载卷到 /data。
DB_PATH: str = _env("FESTIVAL_DB", str(Path(__file__).resolve().parent.parent / "data" / "festival.db"))

# 首次启动且库为空时是否写入演示数据。
SEED_DEMO: bool = _env("SEED_DEMO", "1") == "1"

# 是否允许 POST /api/admin/reset 重新播种（演示/测试用）。
ALLOW_RESET: bool = _env("ALLOW_RESET", "1") == "1"

# 服务监听（仅用于脚本/文档，uvicorn 命令行也可指定）。
HOST: str = _env("FESTIVAL_HOST", "0.0.0.0")
PORT: int = int(_env("FESTIVAL_PORT", "8000"))

FILM_LIMIT = 8
JUDGE_LIMIT = 6
REVIEW_MAX_LEN = 4000
SCORE_MIN = 0
SCORE_MAX = 100
