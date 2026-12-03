from __future__ import annotations

from pathlib import Path

# infrastructure/config/paths.py 位于 <root>/src/infrastructure/config/paths.py：
# parents[0]=config, [1]=infrastructure, [2]=src, [3]=<root>
PROJECT_ROOT_PATH: Path = Path(__file__).resolve().parents[3]

# 字符串形式（项目内多数调用使用 os.path.join，习惯用 str）
PROJECT_ROOT: str = str(PROJECT_ROOT_PATH)

SRC_DIR: str = str(PROJECT_ROOT_PATH / "src")
CONFIG_DIR: str = str(PROJECT_ROOT_PATH / "config")
SETTINGS_FILE: str = str(PROJECT_ROOT_PATH / "config" / "settings.yaml")
SETTINGS_EXAMPLE_FILE: str = str(PROJECT_ROOT_PATH / "config" / "settings.example.yaml")
PRIVATE_KEY_FILE: str = str(PROJECT_ROOT_PATH / "config" / "private_key.pem")
DATA_DIR: str = str(PROJECT_ROOT_PATH / "data")
LOGS_DIR: str = str(PROJECT_ROOT_PATH / "logs")
PLUGINS_DIR: str = str(PROJECT_ROOT_PATH / "data" / "plugins")
CONFIG_PLUGINS_DIR: str = str(PROJECT_ROOT_PATH / "config" / "plugins")
UI_DIR: str = str(PROJECT_ROOT_PATH / "ui")
WEB_ASSETS_DIR: str = str(PROJECT_ROOT_PATH / "ui" / "public")
LOG_FILE: str = str(PROJECT_ROOT_PATH / "logs" / "oopz_bot.log")


def project_path(*parts: str) -> str:
    """以项目根目录为基准拼接路径，返回字符串。"""
    return str(PROJECT_ROOT_PATH.joinpath(*parts))
