from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from oopz_sdk.auth import OopzLoginCredentials
from oopz_sdk.exceptions import OopzPasswordLoginError

import infrastructure.config.settings as settings_store
from infrastructure.config.file_store import config_file_write_lock, replace_text_files_atomically
from infrastructure.config.paths import PRIVATE_KEY_FILE, SETTINGS_FILE

CONFIG_PATH = SETTINGS_FILE
PRIVATE_KEY_PATH = PRIVATE_KEY_FILE
OOPZ_CONFIG_CREDENTIAL_FIELDS = (
    "app_version",
    "device_id",
    "person_uid",
    "jwt_token",
    "credential_phone",
)


def credentials_payload(credentials: OopzLoginCredentials | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(credentials, OopzLoginCredentials):
        return {
            "device_id": credentials.device_id,
            "person_uid": credentials.person_uid,
            "jwt_token": credentials.jwt_token,
            "private_key_pem": credentials.private_key_pem,
            "app_version": credentials.app_version,
        }
    return dict(credentials)


def _private_key_pem_content(pem: str) -> str:
    return pem.strip().replace("\r\n", "\n") + "\n"


def _apply_runtime(
    credentials: Mapping[str, Any],
    *,
    clear_credential_phone: bool = False,
) -> None:
    updates = {
        key: str(credentials.get(key))
        for key in OOPZ_CONFIG_CREDENTIAL_FIELDS
        if credentials.get(key)
    }
    if clear_credential_phone:
        updates["credential_phone"] = ""
    if updates:
        settings_store.OOPZ_CONFIG.update(updates)


def save_credentials(
    credentials: OopzLoginCredentials | Mapping[str, Any],
    *,
    require_private_key: bool = True,
    login_phone: str = "",
) -> list[str]:
    """成对原子保存登录凭据到 config/settings.yaml 与 config/private_key.pem。"""
    payload = credentials_payload(credentials)
    normalized_phone = str(login_phone or payload.get("credential_phone") or "").strip()
    has_identity_update = bool(
        str(payload.get("person_uid") or "").strip()
        or str(payload.get("jwt_token") or "").strip()
    )
    clear_credential_phone = False
    if normalized_phone:
        payload["credential_phone"] = normalized_phone
    elif has_identity_update:
        clear_credential_phone = True
    pem = str(payload.get("private_key_pem") or payload.get("private_key") or "").strip()
    if require_private_key and not pem:
        raise OopzPasswordLoginError("缺少 RSA 私钥，无法写入 private_key.pem")
    field_updates = {
        key: str(payload[key])
        for key in OOPZ_CONFIG_CREDENTIAL_FIELDS
        if payload.get(key) is not None and str(payload[key]) != ""
    }
    if clear_credential_phone:
        field_updates["credential_phone"] = ""
    with config_file_write_lock():
        writes: list[tuple[str, str]] = []
        if field_updates:
            Path(CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)
            writes.append(
                (
                    CONFIG_PATH,
                    settings_store.build_updated_settings_yaml(
                        {"oopz": field_updates}, path=CONFIG_PATH
                    ),
                )
            )
        if pem:
            Path(PRIVATE_KEY_PATH).parent.mkdir(parents=True, exist_ok=True)
            writes.append((PRIVATE_KEY_PATH, _private_key_pem_content(pem)))
        if writes:
            replace_text_files_atomically(writes)
    _apply_runtime(payload, clear_credential_phone=clear_credential_phone)
    return [os.path.basename(path) for path, _content in writes]


async def persist_credentials(
    credentials: OopzLoginCredentials | Mapping[str, Any],
    *,
    login_phone: str = "",
) -> list[str]:
    return await asyncio.to_thread(save_credentials, credentials, login_phone=login_phone)


def load_private_key_from_pem(pem: str):
    return serialization.load_pem_private_key(
        pem.encode("utf-8"),
        password=None,
        backend=default_backend(),
    )


__all__ = [
    "CONFIG_PATH",
    "OOPZ_CONFIG_CREDENTIAL_FIELDS",
    "PRIVATE_KEY_PATH",
    "credentials_payload",
    "load_private_key_from_pem",
    "persist_credentials",
    "save_credentials",
]
