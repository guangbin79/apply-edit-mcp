import stat
from types import SimpleNamespace

import pytest

import server

ORIGINAL = "def f():\n    # TODO\n    return -1\n\nprint(f())\n"
MERGED = "def f():\n    return 42\n\nprint(f())\n"


def resp(code: str) -> str:
    return f"<code>\n{code}</code>"


def test_extract_single():
    assert server.extract_code(resp(MERGED)) == MERGED  # 逐字保留，含尾部换行


def test_extract_requires_wrapper():
    assert server.extract_code("no code block") is None


def test_extract_preserves_inner_code_tags():
    content = "<div><code>x</code></div>\n"
    assert server.extract_code(resp(content)) == content  # 贪婪到最后闭合，内联标签不截断


def test_missing_file(tmp_path):
    out = server.apply_edit(str(tmp_path / "nope.py"), "x")
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")


def test_empty_snippet(tmp_path):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    assert server.apply_edit(str(p), "  ").startswith("[apply-edit-mcp] APPLY FAILED")
    assert p.read_text() == ORIGINAL


def test_noop(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(ORIGINAL))
    assert server.apply_edit(str(p), "snippet").startswith("[apply-edit-mcp] NOOP")


def test_success_writes_and_returns_diff(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("[apply-edit-mcp] APPLIED")
    assert "+    return 42" in out
    assert p.read_text() == MERGED


def test_check_failure_rolls_back(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet", check_cmd="false")
    assert out.startswith("[apply-edit-mcp] CHECK FAILED")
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
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")
    assert p.read_text() == ORIGINAL


def test_crlf_rollback_is_byte_faithful(tmp_path, monkeypatch):
    raw = b"a\r\nb\r\n"
    p = tmp_path / "a.txt"
    p.write_bytes(raw)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("a\r\nb\r\nc\r\n"))
    out = server.apply_edit(str(p), "snippet", check_cmd="false")
    assert out.startswith("[apply-edit-mcp] CHECK FAILED")
    assert p.read_bytes() == raw  # CRLF 原字节回滚


def test_crlf_success_preserves_bytes(tmp_path, monkeypatch):
    p = tmp_path / "a.txt"
    p.write_bytes(b"a\r\nb\r\n")
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("a\r\nb\r\nc\r\n"))
    assert server.apply_edit(str(p), "snippet").startswith("[apply-edit-mcp] APPLIED")
    assert p.read_bytes() == b"a\r\nb\r\nc\r\n"  # 不做 LF 归一


def test_non_utf8_check_output_still_rolls_back(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    (tmp_path / "bad.bin").write_bytes(b"\xff\xfe\x00bad\xff")
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet", check_cmd="cat bad.bin && false")
    assert out.startswith("[apply-edit-mcp] CHECK FAILED")  # 解码容错，不逃逸
    assert p.read_text() == ORIGINAL


def test_newline_only_edit_applies(tmp_path, monkeypatch):
    p = tmp_path / "a.txt"
    p.write_bytes(b"x")  # 无尾换行
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("x\n"))
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("[apply-edit-mcp] APPLIED")  # 纯换行编辑不再误判 NOOP
    assert p.read_bytes() == b"x\n"


def test_external_modification_detected(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)

    def external_write(o, e):
        p.write_bytes(b"external\n")  # 推理期间外部改写
        return resp(MERGED)

    monkeypatch.setattr(server, "request_merge", external_write)
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")
    assert "外部修改" in out
    assert p.read_bytes() == b"external\n"  # 外部版本原样保留


def test_remote_base_url_requires_opt_in(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "BASE_URL", "http://evil.example.com/v1")
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")
    assert "APPLY_ALLOW_REMOTE" in out
    assert p.read_text() == ORIGINAL


def test_conflict_residue_clean_fails(tmp_path, monkeypatch):
    p = tmp_path / "c.txt"
    p.write_text("a\n<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> other\nb\n")
    residue = "a\n<<<<<<< HEAD\nours\nb\n"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(residue))
    out = server.apply_edit(str(p), "s")
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "冲突标记" in out
    assert p.read_text().startswith("a\n<<<<<<< HEAD")  # 原样回滚


def test_conflict_resolved_passes(tmp_path, monkeypatch):
    p = tmp_path / "c.txt"
    p.write_text("a\n<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> other\nb\n")
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("a\nfused\nb\n"))
    out = server.apply_edit(str(p), "s")
    assert out.startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == "a\nfused\nb\n"


def test_pick_content_fallback():
    assert server.pick_content(SimpleNamespace(content="正文", reasoning_content="思考")) == "正文"
    assert server.pick_content(SimpleNamespace(content="", reasoning_content="<code>x</code>")) == "<code>x</code>"
    assert server.pick_content(SimpleNamespace(content="", reasoning_content=None)) == ""


def test_diff_truncation_is_marked(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    big = "\n".join(f"line_{i} = {i}" for i in range(500)) + "\n"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(big))
    out = server.apply_edit(str(p), "snippet")
    assert "[截断：" in out  # 头部保留 + 显式标记


def test_file_mode_preserved(tmp_path, monkeypatch):
    p = tmp_path / "run.sh"
    p.write_text("#!/bin/sh\necho old\n")
    p.chmod(0o755)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("#!/bin/sh\necho new\n"))
    assert server.apply_edit(str(p), "snippet").startswith("[apply-edit-mcp] APPLIED")
    assert stat.S_IMODE(p.stat().st_mode) == 0o755  # 可执行位不丢


def _audit_line(capsys) -> str:
    return capsys.readouterr().err.strip().splitlines()[-1]


def test_trace_prefix_and_stderr_audit(tmp_path, monkeypatch, capsys):
    # 成功路：结果前缀统一 + stderr 审计行五字段齐全
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet", check_cmd="true")
    assert out.startswith("[apply-edit-mcp] APPLIED")
    line = _audit_line(capsys)
    assert line.startswith("[apply-edit-mcp] ")
    for field in ("ts=", "dur=", f"path={str(p)!r}", "check_cmd='true'", "outcome=APPLIED"):
        assert field in line


def test_trace_covers_failure_path(tmp_path, capsys):
    # 失败路：审计行照样落（早退出口也留痕）
    out = server.apply_edit(str(tmp_path / "nope.py"), "x")
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")
    line = _audit_line(capsys)
    assert "outcome=APPLY FAILED" in line and f"path={str(tmp_path / 'nope.py')!r}" in line


def test_trace_covers_exception_path(tmp_path, monkeypatch, capsys):
    # 异常逃逸：留痕 outcome=ERROR 后原样上抛
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)

    def boom(path, snippet, check_cmd):
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "_apply_edit", boom)
    with pytest.raises(RuntimeError):
        server.apply_edit(str(p), "snippet")
    assert "outcome=ERROR" in _audit_line(capsys)


def test_trace_path_is_repr_escaped(tmp_path, capsys):
    # 换行 path 经 repr 转义保持单行，不产生可伪造的第二行审计
    server.apply_edit(f"{tmp_path}/x\n[apply-edit-mcp] ts=FAKE dur=0s path=/etc/shadow outcome=APPLIED", "s")
    err = capsys.readouterr().err
    assert err.count("\n") == 1  # 恰一行审计
    assert "\\n" in err  # 换行被 repr 成字面 \n，未拆行
    assert err.strip().endswith("outcome=APPLY FAILED")  # 记录只以真实 outcome 收尾
