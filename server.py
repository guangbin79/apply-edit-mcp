"""apply-edit-mcp: 忠实转录型代码编辑工具（Osmosis-Apply 后端）。

职责边界：只转录主模型已决策的编辑意图，不做任何代码决策。
失败哲学：一切失败必须是干净失败（文件保持原样 + 明确报错），禁止静默错写。
"""
from __future__ import annotations

import difflib
import os
import re
import subprocess
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from openai import OpenAI

BASE_URL = os.environ.get("APPLY_BASE_URL", "http://127.0.0.1:9931/v1")
MODEL = os.environ.get("APPLY_MODEL", "local")
MAX_TOKENS = int(os.environ.get("APPLY_MAX_TOKENS", "8192"))
CHECK_TIMEOUT = int(os.environ.get("APPLY_CHECK_TIMEOUT", "120"))

# Osmosis-Apply-1.7B 官方训练系统提示，勿改（分布外改写会降低转录保真率）
SYSTEM_PROMPT = """
You are a helpful assistant for a code editor that applies an edit to code to merge them together. That is, you will be given code wrapper in <code> tags and an edit wrapped in <edit> tags, and you will apply the edit to the code.

For example:

<code>
CODE_SNIPPET
</code>

<edit>
EDIT_SNIPPET
</edit>

The code is any type of code and the edit is in the form of:

// ... existing code ...
FIRST_EDIT
// ... existing code ...
SECOND_EDIT
// ... existing code ...
THIRD_EDIT
// ... existing code ...

The merged code must be exact with no room for any errors. Make sure all whitespaces are preserved correctly. A small typo in code will cause it to fail to compile or error out, leading to poor user experience.

Output the code wrapped in <code> tags.
"""

CODE_RE = re.compile(r"<code>(.*?)</code>", re.DOTALL)
mcp = FastMCP("apply-edit")


def extract_code(response: str) -> str | None:
    """从模型输出提取唯一 <code> 块；零个或多个都算干净失败。"""
    matches = CODE_RE.findall(response)
    if len(matches) != 1:
        return None
    return matches[0].strip("\n")


def request_merge(original: str, edit_snippet: str) -> str:
    """调用本地推理服务，返回原始响应文本。"""
    client = OpenAI(base_url=BASE_URL, api_key="local", timeout=300)
    resp = client.chat.completions.create(
        model=MODEL,
        temperature=0,
        max_tokens=MAX_TOKENS,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"<code>\n{original}\n</code>\n\n<edit>\n{edit_snippet}\n</edit>",
            },
        ],
    )
    return resp.choices[0].message.content or ""


def make_diff(path: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


@mcp.tool()
def apply_edit(path: str, edit_snippet: str, check_cmd: str = "") -> str:
    """把主模型产出的 lazy edit snippet 忠实应用到文件。

    path: 目标文件绝对路径。edit_snippet: <edit> 格式的编辑片段（含上下文锚定行）。
    check_cmd: 可选，调用方提供的验收命令（如 'ruff check . && pytest'），非零即回滚。
    返回 unified diff + 验收结果；任何失败都不会改动原文件。
    """
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return f"APPLY FAILED: 文件不存在 {p}"
    if not edit_snippet.strip():
        return "APPLY FAILED: edit_snippet 为空"
    try:
        original = p.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError) as e:
        return f"APPLY FAILED: 读取失败 {e}"

    try:
        response = request_merge(original, edit_snippet)
    except Exception as e:  # 推理服务不可用等，干净失败
        return f"APPLY FAILED: 推理服务错误 {type(e).__name__}: {e}"

    merged = extract_code(response)
    if merged is None:
        return "APPLY FAILED: 模型输出未含唯一 <code> 块（可能超长被截断），原文件未改动"
    # shortcut: 预检仅覆盖格式与非空；锚定存在性深度校验待影子模式数据后升级
    if merged == original.strip("\n"):
        return "NOOP: 合并结果与原文件一致"
    if not merged.endswith("\n"):
        merged += "\n"

    diff = make_diff(p.name, original, merged)
    p.write_text(merged, encoding="utf-8")

    if check_cmd:
        try:
            proc = subprocess.run(
                check_cmd, shell=True, cwd=p.parent,
                capture_output=True, text=True, timeout=CHECK_TIMEOUT,
            )
            ok, output = proc.returncode == 0, (proc.stdout + proc.stderr)[-2000:]
        except subprocess.TimeoutExpired:
            ok, output = False, f"check_cmd 超时（{CHECK_TIMEOUT}s）"
        if not ok:
            p.write_text(original, encoding="utf-8")  # 回滚
            return f"CHECK FAILED: 已回滚，原文件未改动\n--- 验收输出 ---\n{output}\n--- 被回滚的 diff ---\n{diff[-4000:]}"

    return f"APPLIED{'（未提供 check_cmd，请主模型评审下方 diff）' if not check_cmd else '，验收通过'}\n{diff[-4000:]}"


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
