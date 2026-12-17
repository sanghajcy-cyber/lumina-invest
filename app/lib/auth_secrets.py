"""앱 기동 시 인증 비밀값을 검사한다. 공개된 기본값으로는 API를 띄우지 않는다.

Settings가 아니라 기동 단계에서 검사한다. Celery도 같은 Settings를 쓰지만 JWT를 쓰지 않으므로,
인증 설정 문제로 자동매매 워커가 멈추면 안 된다. 오류에는 값을 넣지 않는다.
"""
from __future__ import annotations

from app.config import Settings, settings

MIN_SECRET_BYTES = 32
PLACEHOLDER_MARKS = ("change-me", "changeme", "your-", "your_", "example", "placeholder")


def secret_problems(cfg: Settings = settings) -> list[str]:
    """문제 설명 목록. 비어 있으면 통과다. 값은 담지 않는다."""
    if cfg.ALLOW_INSECURE_DEV_SECRETS:
        return []
    problems = []
    for name in ("JWT_SECRET", "SESSION_SECRET"):
        value = getattr(cfg, name)
        if value == Settings.model_fields[name].default:
            problems.append(f"{name}가 코드 기본값이다")
        elif any(mark in value.lower() for mark in PLACEHOLDER_MARKS):
            problems.append(f"{name}가 예시 값이다")
        elif len(value.encode()) < MIN_SECRET_BYTES:
            problems.append(f"{name}가 {MIN_SECRET_BYTES}바이트보다 짧다")
    if cfg.JWT_SECRET == cfg.SESSION_SECRET:
        problems.append("JWT_SECRET과 SESSION_SECRET이 같다")
    return problems


def require_secure_secrets(cfg: Settings = settings) -> None:
    problems = secret_problems(cfg)
    if problems:
        raise RuntimeError("인증 비밀값 검사 실패: " + "; ".join(problems))
