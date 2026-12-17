"""앱 기동 시 인증 비밀값 검사와 `.env` 교체 도구 (DB 없이 검증)."""
from __future__ import annotations

import importlib.util
import re
import stat
from pathlib import Path

import pytest

from app.config import Settings
from app.lib import auth_secrets as A

GOOD_A, GOOD_B = "a1B2" * 20, "z9Y8" * 20


def _cfg(**kw):
    base = dict(JWT_SECRET=GOOD_A, SESSION_SECRET=GOOD_B, ALLOW_INSECURE_DEV_SECRETS=False)
    return Settings.model_construct(**{**base, **kw})


def test_strong_independent_secrets_pass():
    assert A.secret_problems(_cfg()) == []


@pytest.mark.parametrize("name", ["JWT_SECRET", "SESSION_SECRET"])
def test_code_default_is_rejected(name):
    assert any("코드 기본값" in p for p in A.secret_problems(_cfg(**{name: Settings.model_fields[name].default})))


@pytest.mark.parametrize("value", ["change-me-" + "x" * 40, "your-secret-" + "x" * 40, "EXAMPLE" + "x" * 40])
def test_placeholder_is_rejected(value):
    assert any("예시" in p for p in A.secret_problems(_cfg(JWT_SECRET=value)))


@pytest.mark.parametrize("value", ["", "short", "x" * 31])
def test_short_secret_is_rejected(value):
    assert any("짧다" in p for p in A.secret_problems(_cfg(SESSION_SECRET=value)))


def test_same_secret_for_both_is_rejected():
    assert any("같다" in p for p in A.secret_problems(_cfg(SESSION_SECRET=GOOD_A)))


def test_failure_message_never_contains_the_value():
    secret = "change-me-" + "S3cret" * 8
    with pytest.raises(RuntimeError) as e:
        A.require_secure_secrets(_cfg(JWT_SECRET=secret))
    assert secret not in str(e.value) and "JWT_SECRET" in str(e.value)


def test_dev_override_is_explicit():
    assert A.secret_problems(_cfg(JWT_SECRET=Settings.model_fields["JWT_SECRET"].default, ALLOW_INSECURE_DEV_SECRETS=True)) == []


def test_override_defaults_to_off():
    assert Settings.model_fields["ALLOW_INSECURE_DEV_SECRETS"].default is False


def _tool():
    p = Path(__file__).resolve().parents[1] / "scripts/rotate_auth_secrets.py"
    spec = importlib.util.spec_from_file_location("rotate_auth_secrets", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_rotate_replaces_only_target_keys():
    T = _tool()
    out = T.rotate("A=1\nJWT_SECRET=old\nB=2", {"JWT_SECRET": "n1", "SESSION_SECRET": "n2"})
    assert out == "A=1\nJWT_SECRET=n1\nB=2\nSESSION_SECRET=n2\n"


def test_rotate_keeps_special_characters_literal():
    assert _tool().rotate("JWT_SECRET=old\n", {"JWT_SECRET": r"a\1b"}) == "JWT_SECRET=a\\1b\n"


def test_rotate_refuses_duplicate_key():
    with pytest.raises(ValueError):
        _tool().rotate("JWT_SECRET=a\nJWT_SECRET=b\n", {"JWT_SECRET": "n"})


def _run(tmp_path, monkeypatch, capsys, *extra, backup=True):
    T = _tool()
    env, bk = tmp_path / ".env", tmp_path / "bk"
    env.write_bytes(b"X=1\nJWT_SECRET=old\nKIS=paper")
    if backup:
        bk.write_bytes(env.read_bytes())
    monkeypatch.setattr(T.sys, "argv", ["x", "--env", str(env), "--backup", str(bk), *extra])
    return T.main(), env, capsys.readouterr().out


def test_dry_run_changes_nothing(tmp_path, monkeypatch, capsys):
    rc, env, _ = _run(tmp_path, monkeypatch, capsys)
    assert rc == 0 and env.read_bytes() == b"X=1\nJWT_SECRET=old\nKIS=paper"


def test_apply_needs_matching_backup(tmp_path, monkeypatch, capsys):
    rc, env, _ = _run(tmp_path, monkeypatch, capsys, "--apply", backup=False)
    assert rc == 1 and b"old" in env.read_bytes()


def test_apply_writes_private_file_and_prints_no_value(tmp_path, monkeypatch, capsys):
    rc, env, out = _run(tmp_path, monkeypatch, capsys, "--apply")
    text = env.read_text()
    jwt, session = re.search(r"^JWT_SECRET=(.+)$", text, re.M)[1], re.search(r"^SESSION_SECRET=(.+)$", text, re.M)[1]
    assert rc == 0 and "KIS=paper\n" in text and jwt != session and len(jwt) >= 64
    assert jwt not in out and session not in out and stat.S_IMODE(env.stat().st_mode) == 0o600
