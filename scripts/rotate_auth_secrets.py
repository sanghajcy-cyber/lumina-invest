#!/usr/bin/env python3
"""`.env`의 JWT_SECRET과 SESSION_SECRET을 새 난수로 바꾼다. 기본은 드라이런이고 값은 어떤 경우에도 출력하지 않는다.

두 키만 바꾸고 나머지는 바이트 그대로 둔다. 권한은 600으로 맞추고 원자적으로 교체한다. 백업이 없으면 쓰지 않는다.
사용: rotate_auth_secrets.py --env .env --backup BACKUP [--apply]
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import stat
import sys
import tempfile
from pathlib import Path

KEYS = ("JWT_SECRET", "SESSION_SECRET")
SECRET_BYTES = 64


def rotate(text: str, new: dict[str, str]) -> str:
    """각 키의 대입 줄을 바꾸고, 없으면 끝에 추가한다. 키가 두 번 나오면 실패한다."""
    for key, value in new.items():
        pattern = re.compile(rf"^{key}=.*$", re.M)
        found = len(pattern.findall(text))
        if found > 1:
            raise ValueError(f"{key}가 {found}번 나온다")
        if found:
            text = pattern.sub(lambda _: f"{key}={value}", text)
        else:
            text = text + ("" if text.endswith("\n") else "\n") + f"{key}={value}\n"
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", type=Path, required=True)
    ap.add_argument("--backup", type=Path, required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    before = a.env.read_bytes()
    if not a.backup.is_file() or a.backup.read_bytes() != before:
        print("[중단] 백업이 없거나 현재 파일과 다르다")
        return 1
    new = {k: secrets.token_urlsafe(SECRET_BYTES) for k in KEYS}
    after = rotate(before.decode("utf-8"), new)
    changed = [k for k in KEYS if re.search(rf"^{k}=", before.decode("utf-8"), re.M)]
    print(f"[계획] 교체 {changed}, 추가 {[k for k in KEYS if k not in changed]}, 줄 수 {before.count(10)} -> {after.count(chr(10))}")
    if not a.apply:
        print("[드라이런] 파일 무변경")
        return 0
    fd, tmp = tempfile.mkstemp(dir=a.env.parent, prefix=".env.rotate.")
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(after)
        os.replace(tmp, a.env)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    print("[완료] 값은 출력하지 않았다")
    return 0


if __name__ == "__main__":
    sys.exit(main())
