from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path


def local_user_id(directory: str | Path) -> str:
    path = Path(directory) / f"local-user-{os.getuid()}.id"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        fd, temporary = tempfile.mkstemp(prefix=".local-user-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as output:
                output.write(str(uuid.uuid4()))
            os.chmod(temporary, 0o600)
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary)
    if path.stat().st_uid != os.getuid():
        raise ValueError("本机用户标识文件不属于当前系统账号")
    os.chmod(path, 0o600)
    try:
        return str(uuid.UUID(path.read_text(encoding="ascii").strip()))
    except (ValueError, UnicodeError) as exc:
        raise ValueError("本机用户标识文件无效") from exc
