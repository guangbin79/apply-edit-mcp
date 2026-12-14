"""真实推理链路验证（直调 server.apply_edit，不经 MCP/JSON-RPC 层；需推理服务已启动）。

用法：./serve.sh（或 MODEL_PATH 模式）起服务后，在仓根执行 `uv run python tests/e2e_live.py`。
验收：输出 [apply-edit-mcp] APPLIED，验收通过，且 demo.py 内全部断言由 check_cmd 实跑通过。
"""
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "http://127.0.0.1:9931"

for _ in range(40):
    try:
        urllib.request.urlopen(BASE + "/v1/models", timeout=2)
        break
    except Exception:
        time.sleep(3)
else:
    sys.exit("SERVER NOT READY：先启动推理服务（serve.sh 或 GPU_PY，见 README）")
print("SERVER READY", flush=True)

sys.path.insert(0, str(ROOT))
import server  # noqa: E402

work = Path("/tmp/opencode/apply-e2e")
work.mkdir(parents=True, exist_ok=True)
demo = work / "demo.py"
demo.write_text('''def binary_search(arr, x):
    left = 0
    right = len(arr)

    # TODO: fill out the body of this
    return -1

arr = [1,2,3,4,5,6,7,8,9]

assert binary_search(arr, 0) == -1
assert binary_search(arr, 1) == 0
assert binary_search(arr, 2) == 1
assert binary_search(arr, 3) == 2
assert binary_search(arr, 8) == 7
assert binary_search(arr, 9) == 8
assert binary_search(arr, 10) == -1
print("ALL ASSERTIONS PASSED")
''')

snippet = '''// ... existing code ...
    left = 0
    right = len(arr)

    while(left < right):
        mid = left + (right - left) // 2

        if(arr[mid] == x):
            return mid
        elif(arr[mid] < x):
            left = mid + 1
        else:
            right = mid
    return -1

arr = [1,2,3,4,5,6,7,8,9]
// ... existing code ...'''

t0 = time.time()
out = server.apply_edit(str(demo), snippet, check_cmd=f"python3 {demo}")
print(f"ELAPSED: {time.time()-t0:.1f}s")
print(out)
assert out.startswith("[apply-edit-mcp] APPLIED"), "端到端验证失败"
print("E2E PASS")

# ---- live 冒烟（ag-f62a00）：复现场景 + 正常场景，直击静默假成功修复 ----

# 场景①双折叠退化复现：纯变更行夹双折叠（无上下文行）已证模型复读原文，
# 期望锚定校验干净失败且文件字节不变（复读曾被误报 APPLIED）
repro = work / "repro.py"
REPRO_BYTES = b"line1\nline2\nline3\n"
repro.write_bytes(REPRO_BYTES)
out = server.apply_edit(str(repro), "// ... existing code ...\nCHANGED = 1\n// ... existing code ...")
print(out)
assert out.startswith("[apply-edit-mcp] APPLY FAILED"), f"复读场景应干净失败，实际: {out}"
assert repro.read_bytes() == REPRO_BYTES, "复读场景文件字节必须不变"
print("REPRO SCENARIO PASS")

# 场景②正常合并：变更行带上下文行 → APPLIED 且尾部无新增空行（chat 路线曾多残行）
normal = work / "normal.py"
NORMAL_BYTES = b"a = 1\nb = 2\nc = 3\n"
normal.write_bytes(NORMAL_BYTES)
out = server.apply_edit(
    str(normal),
    "// ... existing code ...\na = 1\nb = 2\nvalue = a + b\nc = 3\n// ... existing code ...",
)
print(out)
assert out.startswith("[apply-edit-mcp] APPLIED"), f"正常场景应 APPLIED，实际: {out}"
assert normal.read_bytes() == b"a = 1\nb = 2\nvalue = a + b\nc = 3\n", f"尾部有新增空行或内容偏移: {normal.read_bytes()!r}"
print("NORMAL SCENARIO PASS")
