"""程序入口。"""

import asyncio
import os
import sys

if sys.platform == "win32":
    os.system("chcp 65001 >nul 2>&1")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from infrastructure.config.logger import enable_file_logging

enable_file_logging()

from application.bootstrap import BotApplication  # noqa: E402
from application.runtime import apply_runtime_overrides, validate_runtime_config  # noqa: E402
from infrastructure.config.settings import migrate_legacy_config_files  # noqa: E402


def main() -> None:
    migrate_legacy_config_files()
    apply_runtime_overrides()
    validate_runtime_config()
    asyncio.run(BotApplication().run())


if __name__ == "__main__":
    main()
