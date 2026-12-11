import pytest

import server

ORIGINAL = "def f():\n    # TODO\n    return -1\n\nprint(f())\n"
MERGED = "def f():\n    return 42\n\nprint(f())\n"


def resp(code: str) -> str:
    return f"<code>\n{code}</code>"


def test_extract_single():
    assert server.extract_code(resp(MERGED)) == MERGED.strip("\n")


def test_extract_zero_and_multiple_fail_cleanly():
    assert server.extract_code("no code block") is None
    assert server.extract_code(resp("a") + resp("b")) is None


def test_missing_file(tmp_path):
    out = server.apply_edit(str(tmp_path / "nope.py"), "x")
    assert out.startswith("APPLY FAILED")


def test_empty_snippet(tmp_path):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    assert server.apply_edit(str(p), "  ").startswith("APPLY FAILED")
    assert p.read_text() == ORIGINAL


def test_noop(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(ORIGINAL))
    assert server.apply_edit(str(p), "snippet").startswith("NOOP")


def test_success_writes_and_returns_diff(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("APPLIED")
    assert "+    return 42" in out
    assert p.read_text() == MERGED


def test_check_failure_rolls_back(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet", check_cmd="false")
    assert out.startswith("CHECK FAILED")
    assert p.read_text() == ORIGINAL  # 字节级回滚


def test_check_success_keeps_change(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet", check_cmd="true")
    assert "验收通过" in out
    assert p.read_text() == MERGED


def test_inference_error_is_clean(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)

    def boom(o, e):
        raise ConnectionError("server down")

    monkeypatch.setattr(server, "request_merge", boom)
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("APPLY FAILED")
    assert p.read_text() == ORIGINAL
