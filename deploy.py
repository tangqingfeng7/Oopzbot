#!/usr/bin/env python3
"""一键部署并启动 Oopz Bot，Linux / macOS / Windows 通用。
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import venv
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
VENV_DIR = ROOT / ".venv"
IS_WINDOWS = os.name == "nt"
MIN_PYTHON = (3, 10)
NETEASE_REPO = "https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced.git"
NETEASE_DOCKER_IMAGE = "moefurina/ncm-api:latest"
NETEASE_DEFAULT_DIR = "NeteaseCloudMusicApi"
REDIS_HOST, REDIS_PORT = "127.0.0.1", 6379
REDIS_CONTAINER_NAME = "oopzbot-redis"
REDIS_VOLUME_NAME = "oopzbot-redis-data"
UI_DIR = ROOT / "ui"
UI_PUBLIC_DIR = UI_DIR / "public"
UI_COMPILED_ASSETS = (
    "admin/bundle/admin-app.js",
    "admin/bundle/admin-app.css",
    "player/bundle/player-app.js",
    "player/bundle/player-app.css",
)
UI_REQUIRED_ASSETS = (
    "player.html",
    "admin/admin-shell-template.html",
    *UI_COMPILED_ASSETS,
)
SCREEN_SHARE_REQUIRED_ASSETS = ("index.html", "style.css", "app.js")

_STEP = 0


def say(message: str) -> None:
    print(f"  {message}", flush=True)


def step(title: str) -> None:
    global _STEP
    _STEP += 1
    print(f"\n[{_STEP}] {title}", flush=True)


def warn(message: str) -> None:
    print(f"  ! {message}", flush=True)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=kwargs.pop("cwd", ROOT), **kwargs)


def run_ok(cmd: list[str], **kwargs) -> bool:
    """跑一条命令，只关心成没成。输出直接透传给用户，装依赖时能看到进度。"""
    try:
        return run(cmd, **kwargs).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def quiet_ok(cmd: list[str]) -> bool:
    return run_ok(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --------------------------------------------------------------------------
# 虚拟环境与 Python 依赖
# --------------------------------------------------------------------------


def load_env_files() -> None:
    """读取 .env.local / .env。

    优先级：已存在的进程环境变量 > .env.local > .env。
    """
    for name in (".env.local", ".env"):
        path = ROOT / name
        if not path.exists():
            continue
        loaded = 0
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export ") and "=" in line[7:]:
                line = line[7:].strip()
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
                loaded += 1
        say(f"已读取 {name}（{loaded} 项）")


def env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def venv_python() -> Path:
    return VENV_DIR / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")


def ensure_python_version() -> None:
    if sys.version_info < MIN_PYTHON:
        need = ".".join(str(x) for x in MIN_PYTHON)
        have = platform.python_version()
        sys.exit(f"需要 Python {need} 或更高版本，当前是 {have}")


def ensure_venv() -> Path:
    python = venv_python()
    if python.exists():
        say(f"虚拟环境已存在：{VENV_DIR}")
        return python
    say(f"创建虚拟环境：{VENV_DIR}")
    try:
        venv.EnvBuilder(with_pip=True, upgrade_deps=False).create(VENV_DIR)
    except Exception as exc:
        # 最常见的原因是这个 Python 没带 ensurepip：Debian/Ubuntu 把它拆成了
        # 单独的包，某些第三方发行版（如 uv 装的解释器）也可能缺。
        shutil.rmtree(VENV_DIR, ignore_errors=True)
        sys.exit(venv_failure_hint(exc))
    if not python.exists():
        sys.exit(f"虚拟环境创建失败，找不到 {python}")
    return python


def venv_failure_hint(exc: Exception) -> str:
    lines = [
        f"创建虚拟环境失败：{exc}",
        "",
        f"当前用的解释器是 {sys.executable}，它可能缺少 venv/ensurepip 组件。",
    ]
    if IS_WINDOWS:
        lines += [
            "建议从 python.org 或微软商店重装 Python，安装时勾选完整组件。",
        ]
    else:
        lines += [
            "常见修法：",
            "  Ubuntu/Debian : sudo apt install python3-venv",
            "  Fedora        : sudo dnf install python3-devel",
            "或者换一个自带 venv 的解释器：PYTHON_BIN=/usr/bin/python3 ./deploy.sh",
        ]
    return "\n".join(lines)


def install_requirements(python: Path) -> None:
    say("安装 Python 依赖（首次会比较久）")
    run_ok([str(python), "-m", "pip", "install", "--upgrade", "pip", "-q"])
    if not run_ok([str(python), "-m", "pip", "install", "-r", "requirements.txt"]):
        sys.exit("Python 依赖安装失败，请看上面的报错。网络问题可以先配好代理再重试。")
    say("Python 依赖就绪")


def is_posix_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return not IS_WINDOWS and callable(geteuid) and geteuid() == 0


def install_browser(python: Path) -> None:
    """装 Playwright Chromium，语音推流要用。装不上不致命，只是没有语音。"""
    if browser_ready(python):
        say("浏览器已就绪")
        return
    # --with-deps 需要管理员权限装系统库，非 root 时退回不带依赖的安装
    cmd = [str(python), "-m", "playwright", "install", "chromium"]
    if is_posix_root():
        cmd.insert(4, "--with-deps")
    if run_ok(cmd):
        say("浏览器就绪")
    else:
        warn("浏览器安装失败，语音功能将不可用（其余功能不受影响）")
        if not IS_WINDOWS:
            warn(f"可手动重试：sudo {python} -m playwright install --with-deps chromium")


# --------------------------------------------------------------------------
# Web 前端与屏幕共享网页资源
# --------------------------------------------------------------------------


_FRONTEND_IGNORED_DIRS = frozenset({"node_modules", "dist", "public", ".git", ".vite"})


def _latest_mtime(paths: list[Path]) -> float:
    """递归计算源码文件里最新的修改时间，跳过 node_modules 等无关目录。"""
    latest = 0.0
    for entry in paths:
        if entry.is_file():
            with contextlib.suppress(OSError):
                latest = max(latest, entry.stat().st_mtime)
        elif entry.is_dir():
            for root_dir, dirnames, filenames in os.walk(entry):
                dirnames[:] = [d for d in dirnames if d not in _FRONTEND_IGNORED_DIRS]
                root_path = Path(root_dir)
                for filename in filenames:
                    with contextlib.suppress(OSError):
                        latest = max(latest, (root_path / filename).stat().st_mtime)
    return latest


def _assets_missing(base_dir: Path, required: tuple[str, ...]) -> list[str]:
    return [
        rel
        for rel in required
        if not (base_dir / rel).is_file() or (base_dir / rel).stat().st_size <= 0
    ]


def _compiled_assets_stale(
    output_dir: Path,
    compiled_outputs: tuple[str, ...],
    source_paths: list[Path],
) -> bool:
    """判断源码是否比现有编译产物更新（无源码目录时按未过期处理）。"""
    latest_src = _latest_mtime(source_paths)
    if latest_src <= 0:
        return False
    try:
        earliest_out = min((output_dir / rel).stat().st_mtime for rel in compiled_outputs)
    except OSError:
        return True
    return latest_src > earliest_out


def ui_assets_stale() -> bool:
    """检查 ui/ 源码是否比已编译的前端产物更新。"""
    if _assets_missing(UI_PUBLIC_DIR, UI_REQUIRED_ASSETS):
        return False
    source_paths = [
        UI_DIR / "src",
        UI_DIR / "package.json",
        UI_DIR / "package-lock.json",
        UI_DIR / "tsconfig.json",
        UI_DIR / "vite.admin.config.ts",
        UI_DIR / "vite.player.config.ts",
    ]
    return _compiled_assets_stale(UI_PUBLIC_DIR, UI_COMPILED_ASSETS, source_paths)


def ui_assets_ready() -> bool:
    """检查管理后台与 Web 播放器静态产物是否已构建就绪且不落后于源码。"""
    return not _assets_missing(UI_PUBLIC_DIR, UI_REQUIRED_ASSETS) and not ui_assets_stale()


def setup_ui_assets(install: bool) -> None:
    """校验管理后台与 Web 播放器静态产物；缺失或源码已更新时通过 ui/ 源码重新构建。"""
    if ui_assets_ready():
        say("Web 前端资源已就绪（无需 Node.js）")
        return
    missing = _assets_missing(UI_PUBLIC_DIR, UI_REQUIRED_ASSETS)
    if missing:
        warn(f"Web 前端资源不完整：{'、'.join(missing)}")
    else:
        warn("检测到 ui/ 前端源码比已编译产物更新，需要重新构建前端资源")
    if not install:
        warn("已跳过安装，Web 播放器或管理后台可能无法正常展示或仍停留在旧版本")
        return
    npm = "npm.cmd" if IS_WINDOWS else "npm"
    if not UI_DIR.is_dir() or not shutil.which(npm):
        if missing:
            warn("缺少已编译的前端产物，且当前找不到 npm，无法自动构建（可安装 Node.js 或使用 Docker 部署）")
        else:
            warn("当前找不到 npm，无法自动重建前端资源，页面可能会继续使用旧版本（可安装 Node.js 或使用 Docker 部署）")
        return
    say("从 ui/ 源码构建管理后台与 Web 播放器前端文件")
    install_cmd = [npm, "ci"] if (UI_DIR / "package-lock.json").is_file() else [npm, "install"]
    commands = (
        install_cmd,
        [npm, "run", "typecheck"],
        [npm, "run", "build"],
    )
    if (
        all(run_ok(command, cwd=UI_DIR) for command in commands)
        and ui_assets_ready()
    ):
        say("Web 前端资源构建完成")
        return
    warn("Web 前端构建失败，Bot 其他功能仍可继续部署")


def installed_plugins_dir() -> Path:
    raw = os.environ.get("BOT_PLUGINS_DIR", "").strip()
    if not raw:
        raw = config_section_string("plugin_market", "plugins_dir") or "data/plugins"
    expanded = Path(os.path.expanduser(raw))
    return expanded if expanded.is_absolute() else (ROOT / expanded)


def screen_share_assets_ready() -> bool:
    """检查已安装的 screen_share 云端插件自带网页文件是否完整。"""
    asset_dir = installed_plugins_dir() / "screen_share" / "assets"
    return not _assets_missing(asset_dir, SCREEN_SHARE_REQUIRED_ASSETS)


# --------------------------------------------------------------------------
# 配置文件
# --------------------------------------------------------------------------


def ensure_dirs() -> None:
    for name in ("data", "data/plugins", "logs"):
        (ROOT / name).mkdir(exist_ok=True)
    say("data/ 与 logs/ 就绪")


SETTINGS_REL_PATH = Path("config") / "settings.yaml"
SETTINGS_EXAMPLE_REL_PATH = Path("config") / "settings.example.yaml"
_MIGRATION_RESULT_PREFIX = "__OOPZ_MIGRATED__:"
_LEGACY_MIGRATE_SCRIPT = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "root = Path(sys.argv[1])\n"
    "src = Path(sys.argv[2])\n"
    "sys.path.insert(0, str(src))\n"
    "from infrastructure.config.settings import migrate_legacy_config_files\n"
    "migrated = migrate_legacy_config_files(\n"
    "    settings_path=str(root / 'config' / 'settings.yaml'),\n"
    "    private_key_path=str(root / 'config' / 'private_key.pem'),\n"
    "    plugin_config_dir=str(root / 'config' / 'plugins'),\n"
    "    legacy_config_paths=(\n"
    "        str(root / 'config' / 'runtime.py'),\n"
    "        str(root / 'config.py'),\n"
    "    ),\n"
    "    legacy_private_key_paths=(\n"
    "        str(root / 'config' / 'private_key.py'),\n"
    "        str(root / 'private_key.py'),\n"
    "    ),\n"
    "    legacy_area_overrides_path=str(root / 'data' / 'area_configs_override.json'),\n"
    ")\n"
    "print('__OOPZ_MIGRATED__:' + json.dumps(migrated, ensure_ascii=False))\n"
)


class LegacyConfigMigrationError(RuntimeError):
    """检测到旧版配置文件但自动迁移失败，为避免覆盖原有配置中止模板生成。"""


def settings_file_path() -> Path:
    return ROOT / SETTINGS_REL_PATH


def has_legacy_config_files() -> bool:
    return (ROOT / "config.py").exists() or (ROOT / "config" / "runtime.py").exists()


def _migration_src_dir() -> Path:
    candidate = ROOT / "src"
    if candidate.is_dir():
        return candidate
    return Path(__file__).resolve().parent / "src"


def _resolve_migration_python(python: Path | None) -> Path:
    if python is not None:
        return python
    candidate = venv_python()
    if candidate.exists():
        return candidate
    return Path(sys.executable)


def migrate_legacy_config_via_python(python: Path) -> list[str]:
    """在指定 Python（优先虚拟环境）中执行旧版 config.py 迁移，返回生成的路径列表。"""
    if not python.exists():
        raise LegacyConfigMigrationError(f"找不到用于迁移配置的 Python 解释器：{python}")
    try:
        proc = subprocess.run(
            [str(python), "-c", _LEGACY_MIGRATE_SCRIPT, str(ROOT), str(_migration_src_dir())],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise LegacyConfigMigrationError(f"无法启动虚拟环境 Python 执行配置迁移：{exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise LegacyConfigMigrationError(detail)

    migrated: list[str] | None = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(_MIGRATION_RESULT_PREFIX):
            raw = line[len(_MIGRATION_RESULT_PREFIX) :]
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise LegacyConfigMigrationError(f"迁移输出解析失败：{exc}") from exc
            if isinstance(parsed, list):
                migrated = [str(item) for item in parsed]
            break

    if migrated is None or not settings_file_path().exists():
        raise LegacyConfigMigrationError("迁移进程未生成 config/settings.yaml")
    return migrated


def ensure_config_files(python: Path | None = None) -> list[str]:
    """准备配置文件：检测到旧配置时用虚拟环境自动迁移，失败时保留现场不回退空白模板。"""
    created: list[str] = []
    target_settings = settings_file_path()
    example_settings = ROOT / SETTINGS_EXAMPLE_REL_PATH
    if not target_settings.exists():
        if has_legacy_config_files():
            interpreter = _resolve_migration_python(python)
            try:
                migrated = migrate_legacy_config_via_python(interpreter)
            except LegacyConfigMigrationError as exc:
                warn(f"迁移旧配置文件失败，已保留现场（未生成空白模板覆盖原配置）：{exc}")
                warn("请先检查旧配置文件与虚拟环境依赖后再重跑部署脚本")
                raise
            for item in migrated:
                rel = Path(item)
                try:
                    created.append(str(rel.relative_to(ROOT)).replace("\\", "/"))
                except ValueError:
                    created.append(str(rel).replace("\\", "/"))
        elif example_settings.exists():
            target_settings.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(example_settings, target_settings)
            created.append("config/settings.yaml")
    for example in (ROOT / "config" / "plugins").glob("*/example.json"):
        target = example.parent / "config.json"
        if not target.exists():
            shutil.copy(example, target)
    if created:
        say(f"已准备配置文件：{'、'.join(created)}")
    else:
        say("配置文件已存在，保持原样")
    return created


def _load_yaml_text(text: str) -> Any:
    """解析 YAML 文本；若系统 Python 未装 PyYAML，自动借用虚拟环境 Python 解析。"""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        py = venv_python()
        if not py.exists():
            raise RuntimeError("当前 Python 未安装 PyYAML 且虚拟环境尚未就绪") from None
        proc = subprocess.run(
            [
                str(py),
                "-c",
                "import json, sys, yaml; print(json.dumps(yaml.safe_load(sys.stdin.read()), ensure_ascii=False))",
            ],
            input=text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            raise RuntimeError(f"解析 YAML 配置失败：{detail}") from None
        return json.loads(proc.stdout)
    return yaml.safe_load(text)


def _dump_yaml_text(data: dict[str, Any]) -> str:
    """将配置字典序列化为干净的 YAML；优先复用项目内格式化器或 PyYAML。"""
    src_dir = _migration_src_dir()
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        py = venv_python()
        if not py.exists():
            raise RuntimeError("当前 Python 未安装 PyYAML 且虚拟环境尚未就绪") from None
        script = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from infrastructure.config.settings import _format_settings_yaml\n"
            "data = json.loads(sys.stdin.read())\n"
            "sys.stdout.write(_format_settings_yaml(data))\n"
        )
        proc = subprocess.run(
            [str(py), "-c", script, str(src_dir)],
            input=json.dumps(data, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
            raise RuntimeError(f"写入 YAML 配置失败：{detail}") from None
        return proc.stdout
    return (
        yaml.safe_dump(
            data,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            width=120,
        ).rstrip("\n")
        + "\n"
    )


def _read_settings_yaml() -> dict[str, Any]:
    """读取 config/settings.yaml；文件不存在或解析失败时返回空字典。"""
    path = settings_file_path()
    if not path.exists():
        return {}
    try:
        data = _load_yaml_text(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_settings_yaml(data: dict[str, Any]) -> None:
    path = settings_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dump_yaml_text(data), encoding="utf-8")


def config_value(key: str, default: str = "") -> str:
    """从 config/settings.yaml 中查找指定字符串字段，读不到就用默认值。"""
    data = _read_settings_yaml()
    for section in data.values():
        if isinstance(section, dict) and key in section and section[key] is not None:
            return str(section[key])
    return default


def netease_dir() -> Path:
    """网易云 API 的目录以 config/settings.yaml 里的 netease.auto_start_path 为准。

    模板默认叫 NeteaseCloudMusicApi，但用户可能改成别的名字，
    写死目录名会把「已经装好」误报成「没装」。
    """
    configured = config_value("auto_start_path", NETEASE_DEFAULT_DIR).strip()
    if not configured:
        return ROOT / NETEASE_DEFAULT_DIR
    path = Path(configured)
    return path if path.is_absolute() else ROOT / path


def browser_ready(python: Path) -> bool:
    """问 Playwright 要 Chromium 的真实路径，比标记文件靠谱。

    标记文件只能反映「本脚本装过」，手动装的或换了环境都会误判成没装。
    """
    if not python.exists():
        return False
    probe = (
        "import sys;"
        "from pathlib import Path;"
        "from playwright.sync_api import sync_playwright;"
        "p=sync_playwright().start();"
        "sys.exit(0 if Path(p.chromium.executable_path).exists() else 1)"
    )
    return quiet_ok([str(python), "-c", probe])


def read_credentials() -> dict[str, str]:
    """读出 config/settings.yaml 里与登录有关的字段，判断能不能连上平台。"""
    oopz = _read_settings_yaml().get("oopz")
    section = oopz if isinstance(oopz, dict) else {}
    return {
        key: str(section.get(key) or "")
        for key in ("login_phone", "login_password", "device_id", "person_uid", "jwt_token")
    }


def has_usable_credentials(values: dict[str, str]) -> bool:
    if values["login_phone"] and values["login_password"]:
        return True
    return bool(values["device_id"] and values["person_uid"] and values["jwt_token"])


def write_login(phone: str, password: str) -> None:
    """把账号密码写进 config/settings.yaml。"""
    path = settings_file_path()
    if not path.exists():
        raise RuntimeError("config/settings.yaml 不存在，无法写入登录凭据")
    parsed = _load_yaml_text(path.read_text(encoding="utf-8"))
    if parsed is None:
        data: dict[str, Any] = {}
    elif isinstance(parsed, dict):
        data = parsed
    else:
        raise RuntimeError("config/settings.yaml 格式无效")
    oopz = data.get("oopz")
    if not isinstance(oopz, dict):
        oopz = {}
        data["oopz"] = oopz
    oopz["login_phone"] = phone
    oopz["login_password"] = password
    _write_settings_yaml(data)


def set_config_field(data: dict[str, Any], section: str, key: str, value: str | bool) -> tuple[dict[str, Any], bool]:
    """在指定配置段内更新字段值。返回更新后的副本和是否写入成功。"""
    if not isinstance(data, dict):
        return data, False
    updated = json.loads(json.dumps(data))
    block = updated.get(section)
    if not isinstance(block, dict):
        return data, False
    block[key] = value
    return updated, True


def plugin_config_path(plugin_name: str) -> Path:
    return ROOT / "config" / "plugins" / plugin_name / "config.json"


def plugin_example_path(plugin_name: str) -> Path:
    return ROOT / "config" / "plugins" / plugin_name / "example.json"


def _read_plugin_config_json(plugin_name: str, *, include_example: bool = False) -> dict[str, Any]:
    candidates = [plugin_config_path(plugin_name)]
    if include_example:
        candidates.append(plugin_example_path(plugin_name))
    for path in candidates:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if isinstance(data, dict):
            return data
    return {}


def _write_plugin_config_json(plugin_name: str, data: dict[str, Any]) -> None:
    path = plugin_config_path(plugin_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def config_section_string(section: str, key: str, default: str = "") -> str:
    """只读取指定配置段的字符串字段，避免命中其他段的同名键。"""
    block = _read_settings_yaml().get(section)
    if isinstance(block, dict) and key in block and block[key] is not None:
        return str(block[key])
    return default


def config_section_flag(section: str, key: str, default: bool = False) -> bool:
    """只读取指定配置段的布尔值。"""
    block = _read_settings_yaml().get(section)
    if isinstance(block, dict) and isinstance(block.get(key), bool):
        return bool(block[key])
    return default


def valid_agora_credential(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{32}", str(value or "").strip()))


def valid_screen_share_url(value: str) -> bool:
    """公网必须 HTTPS；只保留浏览器允许的本机 HTTP 调试例外。"""
    try:
        parsed = urlparse(str(value or "").strip())
    except ValueError:
        return False
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    return bool(
        parsed.scheme == "http"
        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    )


def set_admin_uids(data: dict[str, Any], uids: list[str]) -> tuple[dict[str, Any], bool]:
    """改写顶层的 admin_uids 列表。"""
    if not isinstance(data, dict):
        return data, False
    updated = json.loads(json.dumps(data))
    updated["admin_uids"] = [str(uid).strip() for uid in uids if str(uid).strip()]
    return updated, True


def ask(prompt: str, *, secret_hint: str = "") -> str:
    """问一个可跳过的问题。回车即跳过。"""
    suffix = f"（{secret_hint}）" if secret_hint else ""
    try:
        return input(f"  {prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def ask_secret(prompt: str, *, secret_hint: str = "") -> str:
    """读取敏感项时不回显，防止 Certificate 出现在终端历史或录屏中。"""
    suffix = f"（{secret_hint}）" if secret_hint else ""
    try:
        return getpass.getpass(f"  {prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def configure_screen_share(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """首次部署的可选声网向导；任一项无效时不写入半套配置。"""
    app_id = ask("声网 App ID", secret_hint="32 位十六进制；留空不启用屏幕共享")
    if not app_id:
        return data, False
    certificate = ask_secret(
        "声网 App Certificate",
        secret_hint="32 位十六进制，输入不回显",
    )
    public_url = ask(
        "Bot 对外 HTTPS 地址",
        secret_hint="如 https://bot.example.com",
    ).rstrip("/")
    errors: list[str] = []
    if not valid_agora_credential(app_id):
        errors.append("App ID 必须是 32 位十六进制字符")
    if not valid_agora_credential(certificate):
        errors.append("App Certificate 必须是 32 位十六进制字符")
    if not valid_screen_share_url(public_url):
        errors.append("公网地址必须使用 HTTPS（只有 localhost 可使用 HTTP）")
    if errors:
        for error in errors:
            warn(error)
        warn("未启用屏幕共享，避免写入不完整配置")
        return data, False

    staged = data
    web_updates: tuple[tuple[str, str, str | bool], ...] = (
        ("web_player", "url", public_url),
        ("web_player", "cookie_secure", public_url.startswith("https://")),
        ("web_player", "admin_cookie_secure", public_url.startswith("https://")),
    )
    for section, key, value in web_updates:
        staged, ok = set_config_field(staged, section, key, value)
        if not ok:
            warn(f"配置模板缺少 {section}.{key}，未启用屏幕共享")
            return data, False

    plugin_cfg = _read_plugin_config_json("screen_share", include_example=True)
    plugin_cfg.update({
        "enabled": True,
        "agora_app_id": app_id.lower(),
        "agora_app_certificate": certificate.lower(),
    })
    _write_plugin_config_json("screen_share", plugin_cfg)
    return staged, True


def prompt_optional_settings() -> None:
    """把常用的可选配置过一遍，全都可以直接回车跳过。"""
    data = _read_settings_yaml()
    changed: list[str] = []

    print()
    print("  下面几项都是可选的，直接回车跳过，之后也能在 config/settings.yaml 里改。")

    admin_password = ask_secret("后台管理密码", secret_hint="设了才能打开 /admin 管理页，输入不回显")
    if admin_password:
        data, ok = set_config_field(data, "web_player", "admin_password", admin_password)
        if ok:
            data, _ = set_config_field(data, "web_player", "admin_enabled", True)
            changed.append("后台管理")

    data, screen_share_enabled = configure_screen_share(data)
    if screen_share_enabled:
        changed.append("网页屏幕共享")

    netease_cookie = ask_secret("网易云 Cookie", secret_hint="填了才能听 VIP 音质，输入不回显，可留空")
    if netease_cookie:
        data, ok = set_config_field(data, "netease", "cookie", netease_cookie)
        if ok:
            changed.append("网易云账号")

    proxy = ask("代理地址", secret_hint="如 http://127.0.0.1:7890，不用代理就留空")
    if proxy:
        data, ok = set_config_field(data, "oopz", "proxy", proxy)
        if ok:
            changed.append("代理")

    admin_uid = ask("你的 Oopz 用户 UID", secret_hint="设了之后只有你能用管理命令")
    if admin_uid:
        data, ok = set_admin_uids(data, [u.strip() for u in admin_uid.split(",") if u.strip()])
        if ok:
            changed.append("管理员名单")

    if not changed:
        say("可选配置全部跳过，保持默认")
        return
    _write_settings_yaml(data)
    say(f"已写入：{'、'.join(changed)}")


def prompt_credentials() -> bool:
    """问一次账号密码。返回是否写入成功。"""
    print()
    print("  Bot 需要一个 Oopz 账号才能登录。密码只会写进本机的 config/settings.yaml，不上传。")
    print("  直接回车可跳过，之后手动编辑 config/settings.yaml 也行。")
    try:
        phone = input("  Oopz 手机号/账号: ").strip()
        if not phone:
            return False
        password = ask_secret("Oopz 密码", secret_hint="输入不回显")
        if not password:
            return False
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    try:
        write_login(phone, password)
    except Exception as exc:
        warn(f"写入配置失败：{exc}")
        return False
    say("账号密码已写入 config/settings.yaml")
    return True


# --------------------------------------------------------------------------
# Redis
# --------------------------------------------------------------------------


def redis_alive() -> bool:
    try:
        with socket.create_connection((REDIS_HOST, REDIS_PORT), timeout=1.5):
            return True
    except OSError:
        return False


def linux_package_manager() -> tuple[str, list[str]] | None:
    for manager, install in (
        ("apt-get", ["apt-get", "install", "-y", "redis-server"]),
        ("dnf", ["dnf", "install", "-y", "redis"]),
        ("pacman", ["pacman", "-S", "--noconfirm", "redis"]),
        ("zypper", ["zypper", "install", "-y", "redis"]),
    ):
        if shutil.which(manager):
            return manager, install
    return None


def configured_redis_password() -> str:
    env_password = os.environ.get("BOT_REDIS_PASSWORD")
    if env_password is not None:
        return env_password.strip()
    return config_section_string("redis", "password", "").strip()


def docker_container_exists(name: str) -> bool:
    return quiet_ok(["docker", "container", "inspect", name])


def start_redis_container() -> bool:
    if docker_container_exists(REDIS_CONTAINER_NAME):
        try:
            res = run(
                ["docker", "start", REDIS_CONTAINER_NAME],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            warn(f"启动已有 Redis 容器 {REDIS_CONTAINER_NAME} 失败（已保留原容器）: {exc}")
            return False
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            suffix = f": {detail}" if detail else ""
            warn(f"启动已有 Redis 容器 {REDIS_CONTAINER_NAME} 失败（已保留原容器）{suffix}")
            return False
        return wait_for_redis()

    password = configured_redis_password()
    cmd = [
        "docker", "run", "-d", "--name", REDIS_CONTAINER_NAME,
        "--restart", "unless-stopped",
        "-v", f"{REDIS_VOLUME_NAME}:/data",
        "-p", f"127.0.0.1:{REDIS_PORT}:6379",
    ]
    if password:
        cmd.extend([
            "-e", f"REDIS_PASSWORD={password}",
            "redis:7-alpine",
            "sh", "-c", 'exec redis-server --appendonly yes --requirepass "$REDIS_PASSWORD"',
        ])
    else:
        cmd.extend(["redis:7-alpine", "redis-server", "--appendonly", "yes"])
    if not quiet_ok(cmd):
        return False
    return wait_for_redis()


def try_install_redis() -> bool:
    """尽力装上并拉起 Redis。装不上返回 False，交给调用方降级。"""
    if IS_WINDOWS:
        # Redis 官方不支持 Windows。有 Docker 就用容器顶上，这是最省事的路子。
        if shutil.which("docker"):
            say("用 Docker 启动 Redis 容器")
            if start_redis_container():
                return True
        warn("Windows 没有官方 Redis。可选：装 Docker Desktop、用 WSL，或用 Memurai。")
        return False

    if shutil.which("brew"):
        say("用 Homebrew 安装 Redis")
        if run_ok(["brew", "install", "redis"]):
            run_ok(["brew", "services", "start", "redis"])
            if wait_for_redis():
                return True

    found = linux_package_manager()
    if found is None:
        if shutil.which("docker"):
            say("没有识别到包管理器，改用 Docker 启动 Redis")
            return start_redis_container()
        return False

    manager, install_cmd = found
    root = is_posix_root()
    if not root:
        if not shutil.which("sudo"):
            warn(f"需要管理员权限安装 Redis，请手动执行：sudo {' '.join(install_cmd)}")
            return False
        install_cmd = ["sudo", *install_cmd]
        if manager == "apt-get":
            quiet_ok(["sudo", "apt-get", "update"])
    elif manager == "apt-get":
        quiet_ok(["apt-get", "update"])

    say(f"用 {manager} 安装 Redis（可能需要输入密码）")
    if not run_ok(install_cmd):
        return False

    for service in ("redis-server", "redis"):
        if quiet_ok(["systemctl", "start", service] if root else
                    ["sudo", "systemctl", "start", service]):
            break
    return wait_for_redis()


def wait_for_redis(timeout: float = 15.0) -> bool:
    return wait_for_port(REDIS_HOST, REDIS_PORT, timeout)


def setup_redis(install: bool) -> None:
    if redis_alive():
        say(f"Redis 已在 {REDIS_HOST}:{REDIS_PORT} 运行")
        return
    if not install:
        warn("Redis 未运行，将使用内存队列（重启后队列丢失）")
        warn("屏幕共享依赖真实 Redis，当前将拒绝创建共享")
        return
    say("Redis 未运行，尝试安装")
    if try_install_redis():
        say("Redis 就绪")
    else:
        warn("Redis 装不上，Bot 会退到内存队列，重启后队列丢失")
        warn("屏幕共享将不可用；其他不依赖 Redis 持久权限状态的功能仍可继续")


# --------------------------------------------------------------------------
# 网易云 API（点歌用）
# --------------------------------------------------------------------------


def netease_source_ready(target: Path | None = None) -> bool:
    """判断网易云 API 源码是否已下载完整。"""
    root = target or netease_dir()
    return (root / "app.js").is_file() and (root / "package.json").is_file()


def netease_deps_ready(target: Path | None = None) -> bool:
    """判断网易云 API 声明的运行时 npm 依赖是否已安装完整。"""
    root = target or netease_dir()
    pkg_file = root / "package.json"
    if not pkg_file.is_file():
        return False
    try:
        data = json.loads(pkg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    deps = data.get("dependencies")
    if not isinstance(deps, dict):
        return False
    if not deps:
        return True
    node_modules = root / "node_modules"
    if not node_modules.is_dir():
        return False
    for name in deps:
        pkg_name = str(name or "").strip()
        if not pkg_name:
            continue
        if not (node_modules.joinpath(*pkg_name.split("/")) / "package.json").is_file():
            return False
    return True


def netease_ready(target: Path | None = None) -> bool:
    """源码与运行时依赖均就绪时才认为本地网易云 API 可启动。"""
    root = target or netease_dir()
    return netease_source_ready(root) and netease_deps_ready(root)


def setup_netease(install: bool) -> None:
    target = netease_dir()
    if netease_ready(target):
        say(f"网易云 API 已就绪：{target.name}/")
        return
    if not install:
        if netease_source_ready(target):
            warn("网易云 API 源码已存在但依赖未安装完整，点歌功能不可用")
        else:
            warn("没有网易云 API，点歌功能不可用")
        return
    has_npm = bool(shutil.which("npm") or shutil.which("npm.cmd"))
    has_git = bool(shutil.which("git"))
    if has_npm and (netease_source_ready(target) or has_git):
        if install_netease_from_source(target):
            say("网易云 API 就绪，Bot 启动时会自动拉起")
            return
        warn("网易云 API 安装失败")
    else:
        warn("缺少 git 或 Node.js / npm")

    if start_netease_container():
        say("已用 Docker 启动网易云 API 容器")
        return
    warn("网易云 API 的源码安装和 Docker 兜底都失败，点歌功能暂不可用")
    warn("请根据上方 Git、npm 或 Docker 的错误处理后重跑本脚本")


def install_netease_from_source(target: Path) -> bool:
    """拉取维护中的 fork 并装依赖。源码和依赖都完整时 Bot 才会自动拉起它。"""
    if netease_source_ready(target):
        say(f"检测到已有网易云 API 源码（{target.name}/），补装依赖")
    else:
        say(f"拉取网易云 API 源码到 {target.name}/")
        if target.exists() and any(target.iterdir()):
            warn(f"{target.name}/ 已存在但缺少 app.js 或 package.json，先手动清理再重跑")
            return False
        if not run_ok(["git", "clone", "--depth", "1", NETEASE_REPO, str(target)]):
            return False
        if not netease_source_ready(target):
            warn("拉下来的源码里缺少 app.js 或 package.json，可能上游结构变了")
            return False
    say("安装网易云 API 依赖")
    npm = "npm.cmd" if IS_WINDOWS else "npm"
    # 上游的 prepare 脚本会调用只放在 devDependencies 里的 husky。
    # 生产安装省略 devDependencies 后再执行 prepare，必然报 husky: not found。
    # API 的运行只需要 dependencies，因此生产部署不执行这些开发期生命周期脚本。
    if not run_ok([npm, "install", "--omit=dev", "--ignore-scripts"], cwd=target):
        return False
    if not netease_deps_ready(target):
        warn("npm install 执行结束但运行时依赖仍不完整")
        return False
    return True


def start_netease_container() -> bool:
    if not shutil.which("docker"):
        return False
    say("尝试用 Docker 启动网易云 API")
    quiet_ok(["docker", "rm", "-f", "oopzbot-netease"])
    if not run_ok([
        "docker", "run", "-d", "--name", "oopzbot-netease",
        "--restart", "unless-stopped", "-p", "127.0.0.1:3000:3000", NETEASE_DOCKER_IMAGE,
    ]):
        return False
    if wait_for_port("127.0.0.1", 3000, 20):
        return True
    warn("Docker 容器已创建，但网易云 API 在 20 秒内没有监听 3000 端口")
    run_ok(["docker", "logs", "--tail", "50", "oopzbot-netease"])
    return False


# --------------------------------------------------------------------------
# 体检与启动
# --------------------------------------------------------------------------


def wait_for_port(host: str, port: int, timeout: float) -> bool:
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def find_clash_kernel() -> str | None:
    configured = os.environ.get("CLASH_KERNEL_BIN", "").strip()
    if configured:
        return shutil.which(configured) or (configured if Path(configured).is_file() else None)
    for candidate in ("mihomo", "clash-meta", "clash"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def start_clash(python: Path) -> subprocess.Popen | None:
    """按 .env 里的配置拉起 Clash 内核，并把代理地址交给 Bot。

    有些网络环境连不上 Oopz，必须走代理。返回内核进程，调用方负责收尾。
    """
    workdir = Path(os.environ.get("CLASH_WORKDIR", ROOT / "data" / "clash"))
    source = Path(os.environ.get("CLASH_SOURCE_CONFIG_PATH", workdir / "subscription.yaml"))
    converted = Path(
        os.environ.get("CLASH_CONVERTED_CONFIG_PATH", workdir / "subscription.converted.yaml")
    )
    config = Path(os.environ.get("CLASH_CONFIG_PATH", workdir / "config.yaml"))
    mixed_port = int(os.environ.get("CLASH_MIXED_PORT", "7890"))
    workdir.mkdir(parents=True, exist_ok=True)

    subscription = os.environ.get("CLASH_SUBSCRIPTION_URL", "").strip()
    if subscription:
        say("下载 Clash 订阅")
        try:
            import urllib.request

            with urllib.request.urlopen(subscription, timeout=30) as response:
                source.write_bytes(response.read())
        except Exception as exc:
            warn(f"订阅下载失败：{exc}")
            return None
    elif source.exists():
        pass
    elif config.exists():
        source = config
    else:
        warn("没有 Clash 订阅或配置，设置 CLASH_SUBSCRIPTION_URL 或 CLASH_CONFIG_PATH")
        return None

    if not run_ok([str(python), "tools/convert_subscription.py",
                   "--source", str(source), "--target", str(converted)]):
        warn("订阅转换失败")
        return None

    prepare = [
        str(python), "tools/prepare_clash_config.py",
        "--source", str(converted), "--target", str(config),
        "--mixed-port", str(mixed_port),
        "--socks-port", os.environ.get("CLASH_SOCKS_PORT", "7891"),
        "--external-controller", os.environ.get("CLASH_EXTERNAL_CONTROLLER", "127.0.0.1:9090"),
        "--log-level", os.environ.get("CLASH_LOG_LEVEL", "info"),
    ]
    for flag, name in (
        ("--allow-lan", "CLASH_ALLOW_LAN"),
        ("--bind-address", "CLASH_BIND_ADDRESS"),
        ("--secret", "CLASH_SECRET"),
    ):
        value = os.environ.get(name, "").strip()
        if value:
            prepare += [flag, value]
    if not run_ok(prepare):
        warn("生成 Clash 配置失败")
        return None

    kernel = find_clash_kernel()
    if not kernel:
        warn("找不到 Clash 内核，装 mihomo / clash-meta / clash 或设置 CLASH_KERNEL_BIN")
        return None

    proxy = os.environ.get("BOT_OOPZ_PROXY") or os.environ.get("CLASH_PROXY") or ""
    if not proxy or proxy == "clash":
        proxy = f"http://127.0.0.1:{mixed_port}"
    os.environ["BOT_OOPZ_PROXY"] = proxy

    say(f"启动 Clash 内核：{kernel}")
    log_path = workdir / "kernel.log"
    with open(log_path, "wb") as log_file:
        process = subprocess.Popen(
            [kernel, "-d", str(workdir), "-f", str(config)],
            stdout=log_file, stderr=subprocess.STDOUT, cwd=ROOT,
        )
    if not wait_for_port("127.0.0.1", mixed_port, 20):
        warn(f"Clash 没能就绪，看看 {log_path}")
        process.terminate()
        return None
    say(f"代理已就绪：{proxy}")
    return process


def screen_share_readiness() -> tuple[bool, bool, list[str]]:
    """返回（是否启用、是否就绪、不就绪原因），不回显任何凭据。"""
    plugin_cfg = _read_plugin_config_json("screen_share")
    enabled = bool(plugin_cfg.get("enabled", False))
    if not enabled:
        return False, True, []
    reasons: list[str] = []
    if not valid_agora_credential(str(plugin_cfg.get("agora_app_id") or "")):
        reasons.append("声网 App ID 未正确配置")
    if not valid_agora_credential(str(plugin_cfg.get("agora_app_certificate") or "")):
        reasons.append("声网 App Certificate 未正确配置")
    if not valid_screen_share_url(config_section_string("web_player", "url")):
        reasons.append("对外 Web 地址不是 HTTPS（或 localhost HTTP）")
    if not redis_alive():
        reasons.append("Redis 未就绪")
    if not (installed_plugins_dir() / "screen_share" / "__init__.py").is_file():
        reasons.append("尚未从插件市场安装 screen_share 插件")
    elif not screen_share_assets_ready():
        reasons.append("屏幕共享插件网页资源不完整，请在插件市场重新安装或升级")
    return True, not reasons, reasons


def report(python: Path) -> dict[str, bool]:
    checks = {
        "Python 依赖": python.exists(),
        "浏览器（语音）": browser_ready(python),
        "Web 前端（后台 / 播放器）": ui_assets_ready(),
        "Redis（队列持久化 / 屏幕共享）": redis_alive(),
        "网易云 API（点歌）": netease_ready(),
    }
    config_ok = settings_file_path().exists() and has_usable_credentials(read_credentials())
    checks["Oopz 凭据"] = config_ok
    print()
    print("环境体检")
    for name, ok in checks.items():
        print(f"  [{'OK' if ok else '--'}] {name}")
    screen_enabled, screen_ready, screen_reasons = screen_share_readiness()
    if not screen_enabled:
        print("  [--] 屏幕共享（可选，未启用）")
    else:
        print(f"  [{'OK' if screen_ready else '!!'}] 屏幕共享")
        for reason in screen_reasons:
            print(f"       - {reason}")
    # 屏幕共享是可选功能；未启用不应拦截 Bot 启动。
    checks["屏幕共享"] = screen_ready
    return checks


def launch(python: Path) -> int:
    clash: subprocess.Popen | None = None
    if env_flag("CLASH_AUTO_START") or os.environ.get("CLASH_SUBSCRIPTION_URL", "").strip():
        step("启动 Clash 代理")
        clash = start_clash(python)
        if clash is None:
            warn("代理没起来，直连启动（连不上 Oopz 的话请检查代理配置）")

    print("\n启动 Oopz Bot（Ctrl+C 停止）\n" + "-" * 40, flush=True)
    try:
        return run([str(python), "main.py"]).returncode
    except KeyboardInterrupt:
        return 0
    finally:
        # Bot 退出后内核不收掉会一直占着端口，下次启动就撞上了
        if clash is not None and clash.poll() is None:
            say("停止 Clash 内核")
            clash.terminate()
            try:
                clash.wait(timeout=10)
            except subprocess.TimeoutExpired:
                clash.kill()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="一键部署并启动 Oopz Bot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--no-input", action="store_true", help="不提问，适合服务器无人值守")
    parser.add_argument("--no-start", action="store_true", help="只准备环境，不启动 Bot")
    parser.add_argument("--check", action="store_true", help="只体检，不做任何改动")
    parser.add_argument("--skip-install", action="store_true", help="跳过依赖安装，只启动")
    args = parser.parse_args()

    ensure_python_version()
    print(f"Oopz Bot 一键部署  ({platform.system()} / Python {platform.python_version()})")
    load_env_files()
    # 兼容原 start.sh 的开关，老用户的 .env 不用改
    skip_install = args.skip_install or env_flag("SKIP_INSTALL")

    if args.check:
        report(venv_python())
        return 0

    step("准备虚拟环境")
    python = ensure_venv()

    if not skip_install:
        step("安装 Python 依赖")
        install_requirements(python)
        step("安装浏览器（语音推流用）")
        install_browser(python)

    step("准备配置文件与目录")
    ensure_dirs()
    try:
        created = ensure_config_files(python)
    except LegacyConfigMigrationError:
        return 1

    step("检查 Web 前端资源")
    setup_ui_assets(install=not skip_install)

    step("检查 Redis")
    setup_redis(install=not skip_install)

    step("检查网易云 API")
    setup_netease(install=not skip_install)

    step("检查 Oopz 凭据")
    credentials = read_credentials()
    if has_usable_credentials(credentials):
        say("凭据已配置")
    elif args.no_input:
        warn("缺少 Oopz 凭据，且当前是无人值守模式，不启动")
        warn("请在 config/settings.yaml 的 oopz 段填写 login_phone / login_password 后重跑")
        report(python)
        return 1
    elif not prompt_credentials():
        warn("没有凭据，Bot 无法登录，先不启动")
        warn(f"请编辑 {settings_file_path()} 的 login_phone / login_password 后重跑本脚本")
        report(python)
        return 1

    # 只在首次生成配置时走一遍可选项，之后重跑不再打断
    if created and not args.no_input:
        step("可选配置")
        prompt_optional_settings()

    checks = report(python)

    if args.no_start:
        say("环境已就绪，加上 --skip-install 重跑即可快速启动")
        return 0
    if not checks["Oopz 凭据"]:
        return 1
    return launch(python)


if __name__ == "__main__":
    sys.exit(main())
