from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .candidate_info import normalize_candidate_info


class ProfileCipher:
    def __init__(self, key_path: str | Path, create_if_missing: bool = True):
        try:
            from cryptography.fernet import Fernet, InvalidToken
        except ImportError as exc:
            raise RuntimeError("请安装加密依赖：pip install -e .") from exc
        self._invalid_token = InvalidToken
        key = os.getenv("OPENHAVEN_PROFILE_KEY", "").strip().encode()
        if not key:
            path = Path(key_path)
            if not path.exists() and not create_if_missing:
                raise ValueError("用户信息加密密钥不存在，请恢复密钥文件")
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                fd, temporary = tempfile.mkstemp(prefix=".profile-key-", dir=path.parent)
                try:
                    with os.fdopen(fd, "wb") as output:
                        output.write(Fernet.generate_key())
                    os.chmod(temporary, 0o600)
                    try:
                        os.link(temporary, path)
                    except FileExistsError:
                        pass
                finally:
                    os.unlink(temporary)
            os.chmod(path, 0o600)
            key = path.read_bytes().strip()
        try:
            self._fernet = Fernet(key)
        except (TypeError, ValueError) as exc:
            raise ValueError("用户信息加密密钥无效") from exc

    def encrypt(self, value: dict[str, Any]) -> str:
        data = json.dumps(normalize_candidate_info(value), ensure_ascii=False).encode("utf-8")
        return self._fernet.encrypt(data).decode("ascii")

    def encrypt_fields(self, value: dict[str, str]) -> str:
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        return self._fernet.encrypt(data).decode("ascii")

    def encrypt_bytes(self, value: bytes) -> bytes:
        return self._fernet.encrypt(value)

    def decrypt_bytes(self, value: bytes) -> bytes:
        try:
            return self._fernet.decrypt(value)
        except self._invalid_token as exc:
            raise ValueError("简历数据无法解密，请检查加密密钥") from exc

    def decrypt_fields(self, token: str) -> dict[str, str]:
        try:
            value = json.loads(self._fernet.decrypt(token.encode("ascii")))
            if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                   for k, v in value.items()):
                raise ValueError("任务资料格式错误")
            return value
        except (self._invalid_token, ValueError, TypeError, UnicodeError) as exc:
            raise ValueError("任务资料无法解密，请检查加密密钥") from exc

    def decrypt(self, token: str) -> dict[str, str]:
        try:
            data = self._fernet.decrypt(token.encode("ascii"))
            return normalize_candidate_info(json.loads(data))
        except (self._invalid_token, ValueError, TypeError, UnicodeError) as exc:
            raise ValueError("用户信息无法解密，请检查加密密钥") from exc
