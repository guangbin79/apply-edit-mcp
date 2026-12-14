import importlib.util
import json
import re
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest

import server

_STATS_SPEC = importlib.util.spec_from_file_location(
    "apply_edit_stats", Path(__file__).resolve().parents[1] / "scripts" / "apply-edit-stats.py"
)
stats_mod = importlib.util.module_from_spec(_STATS_SPEC)
_STATS_SPEC.loader.exec_module(stats_mod)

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


# ---- 锚定校验（ag-f62a00：复读原文曾致静默假成功）----
# 注意：snippet 须含原文上下文行，否则被入口上下文行校验（ag-ca9134）先拦，到不了锚定段

FOLDED = "// ... existing code ...\n    # TODO\n    return 42\n// ... existing code ..."


def test_anchor_echo_original_fails(tmp_path, monkeypatch):
    # 模型 think 态复读原文（merged==original）时锚定行缺失，须写盘前干净失败
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(ORIGINAL))
    out = server.apply_edit(str(p), FOLDED)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "锚定行" in out
    assert repr("    return 42") in out  # 报文用 repr 列出缺失行
    assert p.read_text() == ORIGINAL


def test_anchor_out_of_order_fails(tmp_path, monkeypatch):
    # 锚定行全部存在但乱序 → 子序列判定拦截（带上下文行过入口校验，打到锚定段）
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    snippet = (
        "// ... existing code ...\n    # TODO\nsecond = 2\nfirst = 1\n// ... existing code ..."
    )
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("second = 2\n    # TODO\nfirst = 1\n"))
    out = server.apply_edit(str(p), snippet)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and repr("second = 2") in out
    assert p.read_text() == ORIGINAL


def test_anchor_correct_merge_applies(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text("a = 0\nfirst = 0\n")
    snippet = "// ... existing code ...\na = 0\nfirst = 1\n// ... existing code ..."
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("a = 0\nfirst = 1\n"))
    assert server.apply_edit(str(p), snippet).startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == "a = 0\nfirst = 1\n"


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


def test_no_fold_snippet_not_validated(tmp_path, monkeypatch):
    # 非协议 snippet（无折叠标记）保持旧行为，不做锚定校验
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("totally\nunrelated\n"))
    assert server.apply_edit(str(p), "snippet").startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == "totally\nunrelated\n"


def test_pure_deletion_empty_anchor_not_blocked(tmp_path, monkeypatch):
    # 纯删除：snippet 表达删除后的最终状态，双折叠无内容行 → 锚集为空不误拦
    p = tmp_path / "a.py"
    p.write_text("a\nb\nc\n")
    snippet = "// ... existing code ...\n// ... existing code ..."
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("a\n"))
    assert server.apply_edit(str(p), snippet).startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == "a\n"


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


def _mock_client(handler, _real=httpx.Client):
    # _real 经默认参数在 def 时快照真身，防循环内二次包装已补丁的 Client；
    # 须为真子类而非 lambda：openai 客户端对 http_client 做 isinstance(value, httpx.Client) 检查
    class Client(_real):
        def __init__(self, **kw):
            kw.setdefault("transport", httpx.MockTransport(handler))
            super().__init__(**kw)

    return Client


def test_request_merge_completions_no_think_prefill(monkeypatch):
    # completions 路线：prompt 须为 chatml + 空思考预填（no-think），尾缀与参数正确
    seen = {}

    def handler(request):
        seen["path"], seen["body"] = request.url.path, json.loads(request.read())
        return httpx.Response(200, json={"choices": [{"text": "<code>\nmerged</code>"}]})

    monkeypatch.setattr(server.httpx, "Client", _mock_client(handler))
    assert server.request_merge("orig-body", "edit-body") == "<code>\nmerged</code>"
    assert seen["path"].endswith("/completions")
    prompt = seen["body"]["prompt"]
    assert prompt.endswith("<|im_start|>assistant\n<think>\n\n</think>\n\n")
    assert server.SYSTEM_PROMPT.strip() in prompt and "orig-body" in prompt and "edit-body" in prompt
    assert seen["body"]["temperature"] == 0


def test_request_merge_falls_back_to_chat_on_404(monkeypatch):
    # 端点无 /v1/completions（404）→ 回退 chat 路线，pick_content 兜底
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "<code>via-chat</code>"}}]})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    monkeypatch.setattr(server.httpx, "Client", _mock_client(handler))
    assert server.request_merge("o", "e") == "<code>via-chat</code>"
    assert paths[0].endswith("/completions") and paths[-1].endswith("/chat/completions")


def test_prompt_block_no_artifact_blank_line():
    # 尾换行已在原文中时不再补 \n——补出的空行会被模型复读成文件尾残行（实测根因）
    assert server._prompt_block("code", "a\nb\n") == "<code>\na\nb\n</code>"
    assert server._prompt_block("code", "x") == "<code>\nx\n</code>"  # 无尾换行才补


def test_chatml_control_token_clean_fail(tmp_path, monkeypatch):
    # 文件内容含 <|im_end|> 会被服务端当控制符截断重组 prompt：写盘前干净失败
    p = tmp_path / "a.txt"
    p.write_text("chat_template = '<|im_end|>'\n")
    called = []
    monkeypatch.setattr(server, "request_merge", lambda o, e: called.append(1) or "")
    out = server.apply_edit(str(p), "// ... existing code ...\nnew\n// ... existing code ...")
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "控制符" in out
    assert not called  # 不发推理请求
    assert p.read_text() == "chat_template = '<|im_end|>'\n"  # 字节不变


def _conn_env(tmp_path, monkeypatch, alive):
    def boom(o, e):
        raise openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:1/v1"))
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", boom)
    monkeypatch.setattr(server, "backend_alive", lambda *a, **k: alive)
    monkeypatch.setattr(server, "APPLY_START_CMD", "")  # 隔离：不触发按需拉起
    fatal = []
    monkeypatch.setattr(server, "_arm_fatal_exit", lambda: fatal.append(1))
    return server.apply_edit(str(p), "snippet"), fatal, p


def test_backend_alive_false_on_dead_port(monkeypatch):
    monkeypatch.setattr(server, "BASE_URL", "http://127.0.0.1:1/v1")
    assert server.backend_alive() is False


def test_backend_alive_true_on_models_200(monkeypatch):
    def handler(request):
        assert request.url.path.endswith("/models")
        return httpx.Response(200, json={"data": []})
    monkeypatch.setattr(server.httpx, "Client", _mock_client(handler))
    assert server.backend_alive() is True


def test_backend_alive_false_on_non_2xx(monkeypatch):
    for status in (302, 404, 500):
        monkeypatch.setattr(server.httpx, "Client", _mock_client(lambda req, s=status: httpx.Response(s)))
        assert server.backend_alive() is False


def test_backend_alive_retries_within_attempts(monkeypatch):
    # B1 回归：拉起后冷启动留窗——attempts 内前两次 500、第三次 200，须重试到活
    hits = []
    monkeypatch.setattr(server.httpx, "Client", _mock_client(lambda req: httpx.Response(200 if hits.append(1) or len(hits) > 2 else 500)))
    monkeypatch.setattr(server, "RESTART_GRACE", 0.0)
    assert server.backend_alive(attempts=3) is True and len(hits) == 3


def test_connection_error_dead_backend_arms_fatal_exit(tmp_path, monkeypatch):
    out, fatal, p = _conn_env(tmp_path, monkeypatch, alive=False)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED: 推理服务不可达")
    assert fatal == [1] and p.read_text() == ORIGINAL


def test_connection_error_live_backend_stays_up(tmp_path, monkeypatch):
    out, fatal, p = _conn_env(tmp_path, monkeypatch, alive=True)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED: 推理服务错误")
    assert not fatal and p.read_text() == ORIGINAL


def test_startup_gate_dead_backend_refuses(monkeypatch):
    sp_run, mcp_run = [], []
    monkeypatch.setattr(server, "RESTART_GRACE", 0.0)
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: sp_run.append(a))
    monkeypatch.setattr(server.mcp, "run", lambda: mcp_run.append(1))
    monkeypatch.setattr(server, "backend_alive", lambda *a, **k: False)
    monkeypatch.setattr(server, "APPLY_START_CMD", "")
    with pytest.raises(SystemExit) as ei:
        server.main()
    assert ei.value.code == 1 and not sp_run and not mcp_run


def test_startup_gate_alive_backend_enters_run(monkeypatch):
    sp_run, mcp_run = [], []
    monkeypatch.setattr(server, "RESTART_GRACE", 0.0)
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: sp_run.append(a))
    monkeypatch.setattr(server.mcp, "run", lambda: mcp_run.append(1))
    monkeypatch.setattr(server, "backend_alive", lambda *a, **k: True)
    server.main()  # a5：探针活→进 mcp.run，零拉起
    assert mcp_run == [1] and not sp_run

def test_start_cmd_invoked_at_startup_gate(monkeypatch):
    # a6：探针死→APPLY_START_CMD 拉起恰一次（命令串原样）→复探活→进 mcp.run
    sp_run, mcp_run = [], []
    monkeypatch.setattr(server.subprocess, "run", lambda cmd, **k: sp_run.append(cmd))
    monkeypatch.setattr(server.mcp, "run", lambda: mcp_run.append(1))
    probes = iter([False, True])
    monkeypatch.setattr(server, "backend_alive", lambda *a, **k: next(probes))
    monkeypatch.setattr(server, "APPLY_START_CMD", "echo pull-up")
    monkeypatch.setattr(server, "_start_attempted", False)
    server.main()
    assert mcp_run == [1] and sp_run == ["echo pull-up"]


def test_start_cmd_timeout_not_crash(monkeypatch):
    # a6：拉起超时→按失败续探，干净拒启（SystemExit 1）不掀进程
    sp_run, mcp_run = [], []
    def timeout_run(cmd, **k):
        sp_run.append(cmd)
        raise server.subprocess.TimeoutExpired(cmd, 30)
    monkeypatch.setattr(server.subprocess, "run", timeout_run)
    monkeypatch.setattr(server.mcp, "run", lambda: mcp_run.append(1))
    monkeypatch.setattr(server, "backend_alive", lambda *a, **k: False)
    monkeypatch.setattr(server, "APPLY_START_CMD", "sleep 99")
    monkeypatch.setattr(server, "_start_attempted", False)
    with pytest.raises(SystemExit) as ei:
        server.main()
    assert ei.value.code == 1 and not mcp_run and sp_run == ["sleep 99"]


def test_start_cmd_empty_no_invoke(monkeypatch):
    # a7：APPLY_START_CMD 空→零拉起，恒死仍干净拒启
    sp_run, mcp_run = [], []
    monkeypatch.setattr(server.subprocess, "run", lambda *a, **k: sp_run.append(a))
    monkeypatch.setattr(server.mcp, "run", lambda: mcp_run.append(1))
    monkeypatch.setattr(server, "backend_alive", lambda *a, **k: False)
    monkeypatch.setattr(server, "APPLY_START_CMD", "")
    with pytest.raises(SystemExit) as ei:
        server.main()
    assert ei.value.code == 1 and not sp_run and not mcp_run


def test_start_cmd_invoked_when_backend_dead(tmp_path, monkeypatch):
    # 调用期：探针死→APPLY_START_CMD 拉起恰一次→复探活→留守不自杀
    def boom(o, e):
        raise openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:1/v1"))
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", boom)
    probes = iter([False, True])
    monkeypatch.setattr(server, "backend_alive", lambda *a, **k: next(probes))
    sp_run = []
    monkeypatch.setattr(server.subprocess, "run", lambda cmd, **k: sp_run.append(cmd))
    monkeypatch.setattr(server, "APPLY_START_CMD", "echo pull-up")
    monkeypatch.setattr(server, "_start_attempted", False)
    fatal = []
    monkeypatch.setattr(server, "_arm_fatal_exit", lambda: fatal.append(1))
    out = server.apply_edit(str(p), "snippet")
    assert "APPLY FAILED: 推理服务错误 APIConnectionError" in out  # 复活→留守
    assert not fatal and p.read_text() == ORIGINAL and sp_run == ["echo pull-up"]


# ---- 入口上下文行校验（ag-ca9134：无上下文 snippet 注定复读，调推理前拦截）----

ENTRY_BAD = "// ... existing code ...\nbrand_new_line = 1\n// ... existing code ..."


def test_entry_no_context_group_blocks_before_inference(tmp_path, monkeypatch):
    # 双折叠夹组全为新行 → 入口 APPLY FAILED，零推理调用（fail-fast 铁证）
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    called = []
    monkeypatch.setattr(server, "request_merge", lambda o, e: called.append(1) or "")
    out = server.apply_edit(str(p), ENTRY_BAD)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "上下文行" in out
    assert not called
    assert p.read_text() == ORIGINAL


def test_entry_message_has_three_elements(tmp_path, monkeypatch):
    # 报文三要素：字样「上下文行」＋违规组 repr 引用＋「1–3 行」修复指导
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(ORIGINAL))
    out = server.apply_edit(str(p), ENTRY_BAD)
    assert "上下文行" in out
    assert repr("brand_new_line = 1") in out
    assert "1–3 行" in out
    assert "豁免" in out  # 文件首尾折叠可省的说明


def test_entry_group_with_original_line_passes(tmp_path, monkeypatch):
    # 组内含一行原文存在的行（    # TODO）→ 放行
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    snippet = "// ... existing code ...\n    # TODO\n    return 42\n// ... existing code ..."
    merged = "def f():\n    # TODO\n    return 42\n\nprint(f())\n"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(merged))
    assert server.apply_edit(str(p), snippet).startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == merged


def test_entry_head_tail_groups_exempt(tmp_path, monkeypatch):
    # 触及文件首（无首折叠）/尾（无尾折叠）的组全为新行 → 豁免放行
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    snippet = (
        "def g():\n    pass\n// ... existing code ...\n    return -1\n"
        "// ... existing code ...\nprint(g())"
    )
    merged = "def g():\n    pass\n" + ORIGINAL + "print(g())\n"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(merged))
    assert server.apply_edit(str(p), snippet).startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == merged


def test_entry_pure_deletion_group_passes(tmp_path, monkeypatch):
    # 双折叠间只有空行＝组内无内容行（纯删除语义）→ 不违规放行
    p = tmp_path / "a.py"
    p.write_text("a\nb\nc\n")
    snippet = "// ... existing code ...\n\n// ... existing code ..."
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("a\n"))
    assert server.apply_edit(str(p), snippet).startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == "a\n"


def test_entry_no_fold_snippet_skipped(tmp_path, monkeypatch):
    # 无折叠标记＝非协议 snippet → 入口不校验，放行
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("totally\nunrelated\n"))
    assert server.apply_edit(str(p), "snippet").startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == "totally\nunrelated\n"


# ---- 审计 jsonl 双写 + 遵循率统计（ag-62eb6c）----

@pytest.fixture(autouse=True)
def _isolated_audit_log(tmp_path, monkeypatch):
    # 双写审计隔离到测试临时目录，不污染真实 ~/.local/state/apply-edit/audit.jsonl
    monkeypatch.setattr(server, "AUDIT_JSONL", tmp_path / "audit.jsonl")


def test_audit_jsonl_one_line_per_call(tmp_path, monkeypatch):
    # 双写：每次调用恰追加一行合法 JSON（六字段齐全），成功/失败路都留痕
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    server.apply_edit(str(p), "snippet", check_cmd="true")
    server.apply_edit(str(tmp_path / "nope.py"), "x")  # 失败路同样留痕
    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    rows = [json.loads(ln) for ln in lines]
    assert [r["outcome"] for r in rows] == ["APPLIED", "APPLY FAILED"]
    assert rows[0]["path"] == str(p) and rows[0]["corr"] == "a.py" and rows[0]["check_cmd"] == "true"
    assert rows[1]["path"] == str(tmp_path / "nope.py") and rows[1]["corr"] == "nope.py"
    for r in rows:
        assert all(f in r for f in ("ts", "dur", "path", "check_cmd", "outcome", "corr"))


def test_audit_jsonl_write_failure_swallowed(tmp_path, monkeypatch):
    # 双写失败（父路径是文件→mkdir 必败）吞异常，编辑主流程照常
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir")
    monkeypatch.setattr(server, "AUDIT_JSONL", blocker / "audit.jsonl")
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    assert server.apply_edit(str(p), "snippet").startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == MERGED


def test_audit_jsonl_surrogate_write_swallowed(tmp_path, monkeypatch):
    # 审计文件名含孤立代理→写盘抛 UnicodeEncodeError（ValueError 子类，非 OSError），双写吞异常主流程照常
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    monkeypatch.setattr(server, "AUDIT_JSONL", tmp_path / "bad\ud800.jsonl")
    assert server.apply_edit(str(p), "snippet").startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == MERGED


def test_stats_fixture_rates(tmp_path, capsys):
    # fixture：拦截 2（a 绝对 / b 相对）→ 改派 2 → 遵循率 1.0；audit 3 调用 2 APPLIED → 成功率 2/3
    router = tmp_path / "router.jsonl"
    audit = tmp_path / "audit.jsonl"
    router.write_text(
        json.dumps({"t": "T1", "kind": "registered"}) + "\n"
        + json.dumps({"t": "T2", "kind": "block-large", "file": "/repo/src/a.py", "lines": 60}) + "\n"
        + json.dumps({"t": "T3", "kind": "block-streak", "file": "b.py"}) + "\n"
        + json.dumps({"t": "T4", "kind": "edit-miss", "file": "/repo/src/c.py", "streak": 3}) + "\n"
        + "not-json\n"  # 坏行容错
    )
    audit.write_text(
        json.dumps({"ts": "T5", "path": "/repo/src/a.py", "outcome": "APPLY FAILED"}) + "\n"
        + json.dumps({"ts": "T6", "path": "/repo/other/b.py", "outcome": "APPLIED"}) + "\n"
        + json.dumps({"ts": "T7", "path": "/repo/src/c.py", "outcome": "APPLIED"}) + "\n"
    )
    s = stats_mod.stats(stats_mod.load_jsonl(router), stats_mod.load_jsonl(audit))
    assert s["拦截数"] == 2 and s["block-large"] == 1 and s["block-streak"] == 1
    assert s["改派数"] == 2 and s["遵循率"] == 1.0
    assert s["audit总调用"] == 3 and s["APPLIED"] == 2
    assert s["成功率"] == pytest.approx(2 / 3)
    z = stats_mod.stats([], [])  # 零除边界：空输入全 0
    assert z["拦截数"] == 0 and z["改派数"] == 0 and z["遵循率"] == 0.0 and z["成功率"] == 0.0
    stats_mod.main([str(router), str(audit)])  # CLI 输出含「遵循率」（B3）
    out = capsys.readouterr().out
    assert "遵循率" in out and "成功率" in out


def test_stats_skips_bad_shape_rows(tmp_path):
    # 合法 JSON 但非对象/字段类型错（null/数组/标量/file 非 str）→ 跳过不崩（终闸 B-F2/C-F1）
    router = tmp_path / "router.jsonl"
    router.write_text(
        "null\n[1, 2]\n42\n"
        + json.dumps({"kind": "block-large", "file": 123}) + "\n"
        + json.dumps({"kind": "block-streak", "file": "/repo/x.py"}) + "\n"
    )
    audit = tmp_path / "audit.jsonl"
    audit.write_text(json.dumps({"path": 123, "outcome": "APPLIED"}) + "\n")
    s = stats_mod.stats(stats_mod.load_jsonl(router), stats_mod.load_jsonl(audit))
    assert s["拦截数"] == 2 and s["block-large"] == 1 and s["block-streak"] == 1  # file 非 str 计入拦截但 key 归零不可关联
    assert s["改派数"] == 0 and s["遵循率"] == 0.0  # path/file 非 str → 空键不匹配
    assert s["audit总调用"] == 1 and s["APPLIED"] == 1 and s["成功率"] == 1.0


# ---------- 折叠标记入口归一（normalize_folds） ----------

FOLD_ORIGINAL = "def f():\n    a = 1\n    b = 2\n    return -1\n"
FOLD_MERGED = "def f():\n    a = 1\n    b = 22\n    return -1\n"


def test_normalize_folds_variants_canonical():
    cases = {
        "# ... existing code ...": server.FOLD_MARK,  # hash 变体
        "/* ... existing code ... */": server.FOLD_MARK,  # 块注释变体
        "    # ... existing code ...": "    " + server.FOLD_MARK,  # 缩进保留
        "\t/* ... existing code ... */": "\t" + server.FOLD_MARK,
        server.FOLD_MARK: server.FOLD_MARK,  # canonical 恒等
        "# ... existing code ...\r\n": server.FOLD_MARK + "\r\n",  # CRLF 保留
    }
    for src, want in cases.items():
        assert server.normalize_folds(src) == want


def test_normalize_folds_non_fold_verbatim():
    s = "x  =  1   \n\n\tcode()\n中文注释# ... existing code ...\nkeep# tag\n"
    assert server.normalize_folds(s) == s  # 非折叠行逐字保留（含空白/非 ASCII）


def test_normalize_folds_protocol_snippet_identity():
    s = f"{server.FOLD_MARK}\ndef f():\n    a = 1\n{server.FOLD_MARK}\n"
    assert server.normalize_folds(s) == s  # 既有协议 snippet 零改动（零回归基线）


def test_normalize_folds_same_shape_line_kept():
    # 同形守卫：原文已含变体字面行＝引用的内容行，不改写（保锚定执法，防静默变异）
    original = "config = {\n    # ... existing code ...\n    'x': 1,\n}\n"
    s = "# ... existing code ...\nconfig = {\n    # ... existing code ...\n}\n"
    assert server.normalize_folds(s, original) == (
        server.FOLD_MARK + "\nconfig = {\n    # ... existing code ...\n}\n"
    )  # 首行（原文无同形）归一，引用行逐字保留


def test_same_shape_content_line_survives_apply(tmp_path, monkeypatch):
    # 终闸 B1/C5 构造回归：原文含变体形状内容行作上下文锚，应用后逐字落盘
    original = "config = {\n    # ... existing code ...\n    'x': 1,\n}\n"
    merged = "config = {\n    # ... existing code ...\n    'x': 2,\n}\n"
    p = tmp_path / "a.py"
    p.write_text(original)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(merged))
    snippet = (
        f"{server.FOLD_MARK}\nconfig = {{\n    # ... existing code ...\n    'x': 2,\n}}\n{server.FOLD_MARK}\n"
    )
    out = server.apply_edit(str(p), snippet)
    assert out.startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == merged  # `# ...` 字面内容行原样落盘（`#` 未被改写成 `//`）


@pytest.mark.parametrize(
    "fold",
    [
        "# ... existing code ...",
        "/* ... existing code ... */",
        "    # ... existing code ...",
    ],
    ids=["hash", "block", "indent"],
)
def test_fold_variant_accepted_and_canonical(tmp_path, monkeypatch, fold):
    p = tmp_path / "a.py"
    p.write_text(FOLD_ORIGINAL)
    seen = {}

    def fake_merge(o, e):
        seen["original"], seen["snippet"] = o, e
        return resp(FOLD_MERGED)

    monkeypatch.setattr(server, "request_merge", fake_merge)
    snippet = f"{fold}\ndef f():\n    a = 1\n    b = 22\n    return -1\n{fold}\n"
    out = server.apply_edit(str(p), snippet)
    assert out.startswith("[apply-edit-mcp] APPLIED")  # 变体被接受
    assert p.read_text() == FOLD_MERGED
    indent = fold[: -len(fold.lstrip())]
    assert seen["snippet"] == (
        f"{indent}{server.FOLD_MARK}\ndef f():\n    a = 1\n    b = 22\n    return -1\n{indent}{server.FOLD_MARK}\n"
    )  # 送推理的 snippet 已 canonical（缩进保留）


# ---------- 响应增强：大 snippet advisory + 无 check_cmd 醒目警告（ag-3a4111）----------


def test_advisory_pins_content_line_threshold(tmp_path, monkeypatch):
    # A4：非折叠 snippet 内容行 41 >40 → advisory 含「拆多次顺序 apply」；40/39 不含（40＝单次合并可靠上限）
    for n_lines, want in ((41, True), (40, False), (39, False)):
        p = tmp_path / "a.py"
        p.write_text("old\n")
        snippet = "\n".join(f"line_{i} = {i}" for i in range(n_lines))
        monkeypatch.setattr(server, "request_merge", lambda o, e: resp("brand_new_content\n"))
        out = server.apply_edit(str(p), snippet)
        assert out.startswith("[apply-edit-mcp] APPLIED")
        assert ("拆多次顺序 apply" in out) is want, f"n_lines={n_lines}"
        if want:
            assert "40 行为单次合并实测可靠上限" in out


def test_warning_pins_changed_line_threshold(tmp_path, monkeypatch):
    # A5：无 check_cmd 且 diff 变更行（+/-，不含 +++/--- 头）>20 → ⚠ 警告带行数；20/19 → 原文案
    for changed, want in ((21, True), (20, False), (19, False)):
        n_old = changed // 2  # 原文 n_old 行 → merged changed-n_old 行，全行替换＝恰好 changed 变更行
        p = tmp_path / "a.py"
        p.write_text("\n".join(f"a{i} = {i}" for i in range(n_old)) + "\n")
        merged = "\n".join(f"b{i} = {i}" for i in range(changed - n_old)) + "\n"
        monkeypatch.setattr(server, "request_merge", lambda o, e: resp(merged))
        out = server.apply_edit(str(p), "snippet")
        assert out.startswith("[apply-edit-mcp] APPLIED")
        assert ("⚠" in out and "无验收网" in out and f"约 {changed} 行" in out) is want, f"changed={changed}"
        if not want:
            assert "（未提供 check_cmd，请主模型评审下方 diff）" in out


def test_warning_counts_dash_prefix_content_lines(tmp_path, monkeypatch):
    # B 册回归：`---` 内容行（markdown 水平线）删除不被 diff 头排除误吞——opcode 计数不漏报
    # （前缀启发式会把 31 实际变更误计 16 → 警告漏发）
    p = tmp_path / "a.md"
    p.write_text("\n".join("---" if i % 2 else f"para {i}" for i in range(30)) + "\n")
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("stub\n"))
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("[apply-edit-mcp] APPLIED")
    assert "⚠" in out and "无验收网" in out


def test_warning_counts_terminator_only_rewrite(tmp_path, monkeypatch):
    # R2 回归：CRLF→LF 整文件换行改写（每行字节不同，diff 全行 +/-）不得计 0 漏报——
    # 计数切行须与 make_diff 同源 keepends=True（无 keepends 时 60 变更被计 0）
    p = tmp_path / "a.txt"
    p.write_bytes(b"line\r\n" * 30)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("line\n" * 30))
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("[apply-edit-mcp] APPLIED")
    assert "⚠" in out and "约 60 行" in out


def test_warning_never_on_check_cmd_path(tmp_path, monkeypatch):
    # 大变更 + 有 check_cmd → 头部保持「验收通过」，警告不出现（阈值只管无验收网的路）
    p = tmp_path / "a.py"
    p.write_text("old\n")
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("\n".join(f"b{i}" for i in range(30)) + "\n"))
    out = server.apply_edit(str(p), "snippet", check_cmd="true")
    assert "验收通过" in out and "⚠" not in out


# ---- revert_last 撤销面（ag-65b97b：token 化 pre-image 内存回滚）----

@pytest.fixture(autouse=True)
def _clean_pre_images():
    # 撤销表是模块级内存态，逐测清空防串扰
    server._pre_images.clear()
    yield
    server._pre_images.clear()


def _tok_of(out: str) -> str:
    return re.search(r"revert_token=([0-9a-f]{8})", out).group(1)


def _apply_ok(tmp_path, monkeypatch, name="a.py", content=ORIGINAL, merged=MERGED):
    p = tmp_path / name
    p.write_text(content)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(merged))
    out = server.apply_edit(str(p), "snippet")
    assert out.startswith("[apply-edit-mcp] APPLIED")
    return p, _tok_of(out)


def test_apply_success_returns_revert_token(tmp_path, monkeypatch):
    # 缺省参数既有语义不变（零回归哨兵），但 APPLIED 头部带撤销令牌行
    p, tok = _apply_ok(tmp_path, monkeypatch)
    assert re.fullmatch(r"[0-9a-f]{8}", tok)
    assert p.read_text() == MERGED


def test_revert_restores_pre_image_bytes(tmp_path, monkeypatch):
    p, tok = _apply_ok(tmp_path, monkeypatch)
    out = server.apply_edit(str(p), "snippet", revert_token=tok)
    assert out.startswith("[apply-edit-mcp] REVERTED") and f"a/{p.name}" in out  # 撤销 diff
    assert p.read_bytes() == ORIGINAL.encode()  # 回原文字节
    assert tok not in server._pre_images  # 用后即清
    out2 = server.apply_edit(str(p), "snippet", revert_token=tok)
    assert out2.startswith("[apply-edit-mcp] APPLY FAILED")  # 已用 token 二次撤销拒
    assert p.read_bytes() == ORIGINAL.encode()


def test_revert_restores_crlf_bytes(tmp_path, monkeypatch):
    # CRLF 文件：撤销必须字节级还原，不做 LF 归一
    raw = b"a\r\nb\r\n"
    p = tmp_path / "a.txt"
    p.write_bytes(raw)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp("a\r\nb\r\nc\r\n"))
    out = server.apply_edit(str(p), "snippet")
    assert server.apply_edit(str(p), "snippet", revert_token=_tok_of(out)).startswith("[apply-edit-mcp] REVERTED")
    assert p.read_bytes() == raw


def test_revert_wrong_token_rejected_without_enumeration(tmp_path, monkeypatch):
    # 未知 token 统一拒（防探测：不区分未知/已用/路径不符，不枚举有效 token），文件不动
    p, _ = _apply_ok(tmp_path, monkeypatch)
    out = server.apply_edit(str(p), "snippet", revert_token="deadbeef")
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")
    assert p.read_text() == MERGED
    out2 = server.apply_edit(str(tmp_path / "b.py"), "snippet", revert_token="00000000")
    assert out2.startswith("[apply-edit-mcp] APPLY FAILED")


def test_revert_path_mismatch_rejected(tmp_path, monkeypatch):
    # path 与 token 不同时命中 → 拒，两文件均不动
    p, tok = _apply_ok(tmp_path, monkeypatch)
    other = tmp_path / "b.py"
    other.write_text(MERGED)
    out = server.apply_edit(str(other), "snippet", revert_token=tok)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")
    assert p.read_text() == MERGED and other.read_text() == MERGED


def test_check_failed_produces_no_token(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(MERGED))
    out = server.apply_edit(str(p), "snippet", check_cmd="false")
    assert out.startswith("[apply-edit-mcp] CHECK FAILED")
    assert "revert_token=" not in out
    assert not server._pre_images  # CHECK FAILED 不产 token


def test_noop_and_apply_failed_produce_no_token(tmp_path, monkeypatch):
    p = tmp_path / "a.py"
    p.write_text(ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(ORIGINAL))
    out = server.apply_edit(str(p), "snippet")  # NOOP
    assert out.startswith("[apply-edit-mcp] NOOP") and "revert_token=" not in out
    assert not server._pre_images
    server.apply_edit(str(tmp_path / "nope.py"), "x")  # APPLY FAILED（文件不存在）
    assert not server._pre_images


def test_fifo_evicts_beyond_64(tmp_path, monkeypatch):
    # 容量上限 64：第 65 条入表逐出最老（FIFO），被逐出 token 撤销拒且不写盘
    tokens = []
    for i in range(65):
        _p, tok = _apply_ok(tmp_path, monkeypatch, name=f"f{i}.py")
        tokens.append(tok)
    assert len(server._pre_images) == 64
    assert tokens[0] not in server._pre_images and tokens[1] in server._pre_images
    assert tokens[-1] in server._pre_images
    out = server.apply_edit(str(tmp_path / "f0.py"), "snippet", revert_token=tokens[0])
    assert out.startswith("[apply-edit-mcp] APPLY FAILED")
    assert (tmp_path / "f0.py").read_text() == MERGED


def test_reverted_audit_line(tmp_path, monkeypatch, capsys):
    # 撤销路审计行 outcome=REVERTED
    p, tok = _apply_ok(tmp_path, monkeypatch)
    capsys.readouterr()  # 丢弃 APPLIED 的审计行
    out = server.apply_edit(str(p), "snippet", revert_token=tok)
    assert out.startswith("[apply-edit-mcp] REVERTED")
    line = _audit_line(capsys)
    assert "outcome=REVERTED" in line and f"path={str(p)!r}" in line


def test_store_pre_image_threadsafe():
    # ocr R1 回归：跨文件并发存取互不互斥（per-file 锁护不到共享表），逐出竞态曾可 KeyError
    errors: list[Exception] = []

    def store(n: int) -> None:
        try:
            for _ in range(50):
                server._store_pre_image(Path(f"/tmp/ocr-r1-{n}.py"), b"data", b"data")
        except Exception as e:  # noqa: BLE001 — 竞态探针须全收
            errors.append(e)

    threads = [threading.Thread(target=store, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(server._pre_images) <= server.REVERT_LIMIT


# ---- 模型退化输出三门＋撤销面加固（ag-92ec93：审计 1-6）----

_DROP_F = server.FOLD_MARK
_DROP_SNIPPET = f"{_DROP_F}\nline_10 = 10\nline_11 = CHANGED\nline_12 = 12\n{_DROP_F}"
_DROP_ORIGINAL = "\n".join(f"line_{i} = {i}" for i in range(50)) + "\n"


def test_fold_leak_echo_rejected(tmp_path, monkeypatch):
    # A1 泄漏门：模型回显 snippet 本体（折叠行未展开进 merged）→ 写盘前干净失败、字节不变
    p = tmp_path / "a.py"
    p.write_text(_DROP_ORIGINAL)
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(_DROP_SNIPPET))
    out = server.apply_edit(str(p), _DROP_SNIPPET)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "折叠标记" in out
    assert repr(_DROP_F) in out and "改用小段原生编辑" in out
    assert p.read_text() == _DROP_ORIGINAL


def test_fold_leak_literal_in_original_passes(tmp_path, monkeypatch):
    # A2/A5 同形豁免兼尾门或分支：原文自带裸折叠行、merged 保留该行、末内容行被替换 → APPLIED
    original = "a = 1\n// ... existing code ...\nb = 2\n"
    merged = "a = 1\n// ... existing code ...\nb = 22\n"
    p = tmp_path / "a.py"
    p.write_text(original)
    snippet = f"{_DROP_F}\na = 1\nb = 22\n{_DROP_F}"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(merged))
    out = server.apply_edit(str(p), snippet)
    assert out.startswith("[apply-edit-mcp] APPLIED")
    assert p.read_text() == merged  # 裸折叠行逐字节落盘


def test_head_tail_drop_rejected(tmp_path, monkeypatch):
    # A3/A4 头门＋尾门：锚行按序仍在但头/尾被静默截断 → 拦
    assert _DROP_SNIPPET.splitlines()[-1].strip() == _DROP_F  # 前置：尾行必须是折叠行
    lines = _DROP_ORIGINAL.splitlines()
    p = tmp_path / "a.py"
    p.write_text(_DROP_ORIGINAL)
    # 丢头：自 line_10 起到尾（锚行全在、merged 首行≠原文首行）
    head_drop = "\n".join(lines[10:11] + ["line_11 = CHANGED"] + lines[12:]) + "\n"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(head_drop))
    out = server.apply_edit(str(p), _DROP_SNIPPET)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "折叠头部" in out
    assert p.read_text() == _DROP_ORIGINAL
    # 丢尾：line_0..line_30 且 line_11 改 CHANGED（merged 尾行≠原文尾行且≠末内容行）
    tail_drop = "\n".join(lines[:11] + ["line_11 = CHANGED"] + lines[11:31]) + "\n"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(tail_drop))
    out = server.apply_edit(str(p), _DROP_SNIPPET)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "折叠尾部" in out
    assert p.read_text() == _DROP_ORIGINAL


def test_half_file_middle_drop_rejected(tmp_path, monkeypatch):
    # A6 半文件门：原文 100 行、头尾俱全、中段大块丢（merged×2 < 原文行数）→ 拦下静默截断
    original = "\n".join(f"line_{i} = {i}" for i in range(100)) + "\n"
    lines = original.splitlines()
    f = server.FOLD_MARK
    snippet = f"{f}\nline_49 = 49\nline_50 = CHANGED\nline_51 = 51\n{f}"
    p = tmp_path / "a.py"
    p.write_text(original)
    merged = "\n".join(lines[:20] + ["line_49 = 49", "line_50 = CHANGED", "line_51 = 51"] + lines[81:]) + "\n"
    monkeypatch.setattr(server, "request_merge", lambda o, e: resp(merged))
    out = server.apply_edit(str(p), snippet)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "半文件" in out
    assert "整文件重写" in out and p.read_text() == original


def test_revert_refuses_external_modification(tmp_path, monkeypatch):
    # A9 撤销外部修改门：apply→外部改写→revert 拒；同 token 二次 revert 仍拒（token 先扣）
    p, tok = _apply_ok(tmp_path, monkeypatch)
    p.write_text("external edit\n")
    out = server.apply_edit(str(p), "snippet", revert_token=tok)
    assert out.startswith("[apply-edit-mcp] APPLY FAILED") and "外部修改" in out
    assert "token 已消耗不可重试" in out
    assert p.read_text() == "external edit\n"  # 外部内容保留
    out2 = server.apply_edit(str(p), "snippet", revert_token=tok)
    assert out2.startswith("[apply-edit-mcp] APPLY FAILED")
    assert p.read_text() == "external edit\n"


def test_revert_byte_budget_evicts(monkeypatch, tmp_path):
    # A11 字节预算：REVERT_BYTES=150 → 120B+120B 逐最老；201B 单条自逐出＝表空 token 即刻失效
    monkeypatch.setattr(server, "REVERT_BYTES", 150)
    p = tmp_path / "b.py"
    t1 = server._store_pre_image(p, b"a" * 120, b"")
    assert server._pre_images[t1] == (p, b"a" * 120, b"")
    t2 = server._store_pre_image(p, b"b" * 120, b"")
    assert t1 not in server._pre_images and t2 in server._pre_images  # 120+120>150 → 前者被逐
    t3 = server._store_pre_image(p, b"c" * 201, b"")
    assert t3 not in server._pre_images and not server._pre_images  # 单条 201>150 自逐出＝表空
