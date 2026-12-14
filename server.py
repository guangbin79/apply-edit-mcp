"""apply-edit-mcp: 忠实转录型代码编辑工具（Osmosis-Apply 后端）。

职责边界：只转录主模型已决策的编辑意图，不做任何代码决策（含换行/空白零改写）。
失败哲学：一切失败必须是干净失败（原文件字节不变 + 明确报错），禁止静默错写。
写盘保证：同目录临时文件 + os.replace 原子替换，写失败原文件构造性不动。
"""
from __future__ import annotations

import difflib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
from mcp.server.fastmcp import FastMCP
from openai import APIConnectionError, NotFoundError, OpenAI

BASE_URL = os.environ.get("APPLY_BASE_URL", "http://127.0.0.1:9931/v1")
MODEL = os.environ.get("APPLY_MODEL", "local")
MAX_TOKENS = int(os.environ.get("APPLY_MAX_TOKENS", "8192"))
CHECK_TIMEOUT = int(os.environ.get("APPLY_CHECK_TIMEOUT", "120"))
RESTART_GRACE = float(os.environ.get("APPLY_RESTART_GRACE", "2"))
APPLY_START_CMD = os.environ.get("APPLY_START_CMD", "")
DIFF_CLIP = 4000
# 双写审计 jsonl：每次调用追加一行（影子数据源，供遵循率统计；写失败吞异常不影响主流程）
AUDIT_JSONL = Path.home() / ".local" / "state" / "apply-edit" / "audit.jsonl"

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

FOLD_MARK = "// ... existing code ..."

# 贪婪到最后一个 </code>：文件内容自带内联 <code> 标签（HTML/MD/JSX）时不被截断
CODE_RE = re.compile(r"<code>\n?(.*)</code>", re.DOTALL)
# git 冲突标记：行首（允许缩进）7 符号 + 空格或行尾（\r? 容忍 CRLF；=======$ 允许纯分隔线）
# 武装判定只认 <<< 或 >>>（setext markdown 的孤立 ======= 不触发门，防误拦文档）
ARM_RE = re.compile(r"^[ \t]*(<{7}|>{7})( |\r?$)", re.MULTILINE)
RESIDUE_RE = re.compile(r"^[ \t]*(<{7}|={7}|>{7})( |\r?$)", re.MULTILINE)
# 折叠标记变体行（整行匹配）：`# ...`/`/* ... */`/带缩进前缀；尾随空白容忍，\r 用前瞻不消费（CRLF 保留）
FOLD_LINE_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?://|#|/\*) \.\.\. existing code \.\.\.(?: \*/)?[ \t]*(?=\r?$)",
    re.MULTILINE,
)
mcp = FastMCP("apply-edit")


def normalize_folds(edit_snippet: str, original: str = "") -> str:
    """折叠标记入口归一：变体折叠行 canonicalize 为字面量 FOLD_MARK（保留原缩进），非折叠行逐字保留。

    同形守卫：变体行与原文某行逐字相同时不改写——折叠标记是省略占位，不会逐字出现在原文；
    同形行按引用的内容行对待（保住锚定执法，防文档/fixture 类字面行被静默改写）。
    已知边界：真折叠与原文字面行逐字巧合时，本守卫保留字面行可使 snippet 不含 FOLD_MARK，
    退化为非协议片段——两道校验按既有语义跳过（＝本函数引入前基线行为），非新开校验绕过。
    """
    orig = set(original.splitlines())
    return FOLD_LINE_RE.sub(
        lambda m: m.group(0) if m.group(0) in orig else f"{m['indent']}{FOLD_MARK}",
        edit_snippet,
    )


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


# revert 撤销面：APPLIED 成功后的 pre-image 内存表（key=token, value=(path, 原文件字节, apply 后写盘字节)）；
# 仅内存态——server 重启即全部失效（apply_edit docstring 声明的限制），
# 条数 64 FIFO＋字节预算 256MiB 双上限 FIFO 逐出防内存增长
REVERT_LIMIT = 64
REVERT_BYTES = 256 << 20
_pre_images: dict[str, tuple[Path, bytes, bytes]] = {}
_pre_images_lock = threading.Lock()  # 表锁：跨文件并发全互斥（per-file 锁只护同文件；锁序恒 file→pre_images，无死锁）
_REJECT_TOKEN = "APPLY FAILED: revert_token 无效或已用（单次有效，撤销请以最新 APPLIED 返回的 token 重调）"


def _store_pre_image(p: Path, raw: bytes, post: bytes) -> str:
    tok = uuid.uuid4().hex[:8]
    with _pre_images_lock:
        _pre_images[tok] = (p, raw, post)
        total = sum(len(v[1]) + len(v[2]) for v in _pre_images.values())
        while _pre_images and (len(_pre_images) > REVERT_LIMIT or total > REVERT_BYTES):
            # dict 保插入序 → 首键即最老（FIFO）；表空卫哨防 next(iter) StopIteration。
            # 单条超字节预算会把刚入表的自己逐出＝token 即刻失效
            k, v = next(iter(_pre_images.items()))
            del _pre_images[k]
            total -= len(v[1]) + len(v[2])
    return tok


def _revert(path: str, revert_token: str) -> str:
    """撤销路：token 与 path 双命中 → 同文件锁内复核后原子写回 pre-image 并清除 token；
    apply 后被外部改写即拒（现文件原样保留）；未知/已用/路径不符统一拒（不区分、不枚举有效 token，防探测）。"""
    p = Path(path).expanduser().resolve()
    entry = _pre_images.get(revert_token)  # 快速路：GIL 下 dict.get 原子；权威判定在锁内复核
    if entry is None or entry[0] != p:
        return _REJECT_TOKEN
    with _lock_for(str(p)):
        with _pre_images_lock:
            if _pre_images.get(revert_token) is not entry:  # 并发同 token 双撤/已被逐出：表锁内复核
                return _REJECT_TOKEN
            del _pre_images[revert_token]  # 先扣 token（单次有效）：与逐出同锁，竞态不可能
        try:
            current = p.read_bytes()
        except OSError as e:
            return f"APPLY FAILED: 撤销读取现文件失败 {e}（未写盘；token 已消耗不可重试，请以当前文件状态重新编辑）"
        if current != entry[2]:  # apply 后被外部改写：撤销拒绝覆盖外部修改，现文件原样保留
            return (
                "APPLY FAILED: 现文件与该次 apply 写盘字节不一致（apply 后被外部修改），"
                "撤销拒绝覆盖外部修改，现文件原样保留；token 已消耗不可重试，请基于当前文件状态重新编辑"
            )
        try:
            atomic_write(p, entry[1])
        except OSError as e:
            return f"APPLY FAILED: 撤销写盘失败 {e}（原子写，原文件未受影响；token 已消耗不可重试）"
    diff = make_diff(p.name, current.decode("utf-8", "replace"), entry[1].decode("utf-8", "replace"))
    return f"REVERTED: 已写回撤销前字节（{p}）\n{clip_head(diff)}"


def extract_code(response: str) -> str | None:
    """提取 <code> 包裹内容，除包装后的一个换行外逐字保留（含尾部换行、CRLF、内联标签）。"""
    m = CODE_RE.search(response)
    return m.group(1) if m else None


def atomic_write(p: Path, data: bytes) -> None:
    """同目录临时文件 + os.replace：任何失败都不会留下半截目标文件。"""
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, stat.S_IMODE(p.stat().st_mode))  # 保留原权限位（0755 脚本不变 0600）
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def pick_content(msg) -> str:
    """优先正文；llama-server 的 Qwen3 模板会把全部输出划进 reasoning_content（content 为空），
    vLLM 等 reasoning 分离实现同理——双通道兜底。"""
    return msg.content or getattr(msg, "reasoning_content", None) or ""


def backend_alive(timeout: float = 3.0, attempts: int = 1) -> bool:
    # GET {BASE_URL}/models：2xx 即活；非 2xx 与 httpx/OSError 一律死；attempts>1 时间隔 RESTART_GRACE 重试
    for i in range(attempts):
        try:
            with httpx.Client(trust_env=False, timeout=timeout) as http:
                if http.get(f"{BASE_URL}/models").is_success:
                    return True
        except (httpx.HTTPError, OSError): pass
        if i < attempts - 1: time.sleep(RESTART_GRACE)
    return False


_start_attempted = False  # 卫哨：每进程生命周期至多拉起一次，防探活循环变相自动重启
_start_lock = threading.Lock()  # 串行化在途拉起：并发败者阻塞等待后按失败续探，不在拉起在途时误判自杀


def _try_start_backend() -> bool:
    # 任意 shell 命令按需拉起（便携，替代旧 systemctl 单元）；未配/已拉起过/非零/超时/缺失→False（调用方续探走失败路径）
    global _start_attempted
    if not APPLY_START_CMD or _start_attempted:
        return False
    with _start_lock:
        if _start_attempted:  # 阻塞期间已被首次尝试消费
            return False
        _start_attempted = True
        try:
            subprocess.run(APPLY_START_CMD, shell=True, timeout=30, capture_output=True, check=True)
            return True
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError):
            return False


def _arm_fatal_exit() -> None:
    # 1s 后冲刷 stdio 再 os._exit(2)，冲刷失败不拦自杀；已知边界：并发另一调用的 check_cmd 会被孤儿化且回滚放弃（复合小概率窗口，实际出现再升级）
    def _die():
        try:
            sys.stdout.flush(), sys.stderr.flush()
        finally:
            os._exit(2)
    threading.Timer(1.0, _die).start()


def _prompt_block(tag: str, body: str) -> str:
    # body 自带尾换行时不再补 \n：补出的空行会被转录模型当原文一部分复读（文件尾残行根因，实测 4/4 复现）
    pad = "" if body.endswith("\n") else "\n"
    return f"<{tag}>\n{body}{pad}</{tag}>"


def request_merge(original: str, edit_snippet: str) -> str:
    """调用本地推理服务，返回原始响应文本。

    首选 /v1/completions：手拼 Qwen3 chatml 并以空思考预填，抑制 llama_cpp.server
    + gguf 内嵌模板下的 think 态（think 态复读原文造成静默假成功）。
    端点无 completions（404）→ 回退 chat 路线（pick_content 兜底 reasoning 分离实现）。
    """
    # trust_env=False：本地端点不读代理环境变量（socks:// 等 scheme 会让 httpx 初始化即炸，
    # 且本地推理流量本就不该走代理）
    http = httpx.Client(trust_env=False, timeout=300)
    client = OpenAI(base_url=BASE_URL, api_key="local", http_client=http)
    user = f"{_prompt_block('code', original)}\n\n{_prompt_block('edit', edit_snippet)}"
    prompt = (
        f"<|im_start|>system\n{SYSTEM_PROMPT.strip()}<|im_end|>\n"
        f"<|im_start|>user\n{user}<|im_end|>\n"
        "<|im_start|>assistant\n<think>\n\n</think>\n\n"
    )
    try:
        resp = client.completions.create(
            model=MODEL,
            prompt=prompt,
            temperature=0,
            max_tokens=MAX_TOKENS,
        )
        return resp.choices[0].text
    except NotFoundError:
        resp = client.chat.completions.create(
            model=MODEL,
            temperature=0,
            max_tokens=MAX_TOKENS,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
        )
        return pick_content(resp.choices[0].message)


def anchor_missing(merged: str, edit_snippet: str) -> list[str]:
    """锚定校验：snippet 含折叠标记时，merged 必须按序包含其全部非空非折叠行。

    子序列判定；空行不入锚集；折叠标记按 strip 比对，内容行按原文精确比对。
    返回缺失/乱序行（空列表＝通过或非协议 snippet 不校验）。纯删除时锚集为空，不拦。
    """
    if FOLD_MARK not in edit_snippet:  # 非协议 snippet，保持旧行为不校验
        return []
    anchors = [ln for ln in edit_snippet.splitlines() if ln.strip() and ln.strip() != FOLD_MARK]
    if not anchors:
        return []
    stream = iter(merged.splitlines())
    return [want for want in anchors if not any(have == want for have in stream)]


def _fold_groups(edit_snippet: str) -> list[list[str]]:
    """折叠标记夹段分组：返回已收组（相邻折叠标记之间的行，含空行）；首段尾段不入组。"""
    groups: list[list[str]] = []
    cur: list[str] = []
    folded = False  # 首个折叠标记前是 snippet 首段，豁免
    for ln in edit_snippet.splitlines():
        if ln.strip() == FOLD_MARK:
            if folded:
                groups.append(cur)
            cur = []
            folded = True
        else:
            cur.append(ln)
    return groups  # 尾段（末折叠标记之后）不入组


def context_missing(original: str, edit_snippet: str) -> list[list[str]]:
    """入口校验：协议 snippet 中两侧皆折叠标记的内容组必须至少含一行原文行。

    分组按折叠标记夹段，空行不计入组内判定；纯删除（组内无内容行）不违规；
    触及 snippet 首尾（无首/尾折叠）的组豁免。返回违规组的原始行（供报文 repr 定位）。
    """
    if FOLD_MARK not in edit_snippet:  # 非协议 snippet，不校验
        return []
    orig = set(original.splitlines())
    return [
        g for g in _fold_groups(edit_snippet)
        if any(ln.strip() for ln in g) and not any(ln in orig for ln in g if ln.strip())
    ]


def make_diff(path: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def clip_head(s: str, limit: int = DIFF_CLIP) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n... [截断：共 {len(s)} 字符，仅显示前 {limit}；完整变更以文件/git diff 为准]"


def clip_tail(s: str, limit: int = 2000) -> str:
    if len(s) <= limit:
        return s
    return f"[截断：仅显示尾部 {limit}/{len(s)} 字符]\n" + s[-limit:]


def _audit(path: str, check_cmd: str, outcome: str, dur: float) -> None:
    """stderr 单行审计（trace）；整行含换行一次 write，多线程下不串行交叠。
    双写：同字段追加一行 JSON 到 AUDIT_JSONL（影子数据源，best-effort 不影响主流程）。"""
    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    sys.stderr.write(
        f"[apply-edit-mcp] ts={ts} dur={dur:.3f}s"
        f" path={path!r} check_cmd={check_cmd!r} outcome={outcome}\n"
    )
    sys.stderr.flush()
    try:
        AUDIT_JSONL.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_JSONL.open("a", encoding="utf-8") as f:
            f.write(json.dumps(
                {"ts": ts, "dur": round(dur, 3), "path": path, "check_cmd": check_cmd,
                 "outcome": outcome, "corr": Path(path).name},
                ensure_ascii=False,
            ) + "\n")
    except (OSError, ValueError):
        pass  # 影子日志失败不影响编辑主流程（UnicodeEncodeError 属 ValueError，不在 OSError 内）


@mcp.tool()
def apply_edit(path: str, edit_snippet: str, check_cmd: str = "", revert_token: str = "") -> str:
    """把主模型产出的 lazy edit snippet 忠实应用到文件。

    path: 目标文件绝对路径（无工作区约束，信任边界在调用方，勿指向敏感文件）。
    edit_snippet: 编辑片段，迷你契约——
      - 未改动行折叠为字面量 `// ... existing code ...`（任何语言同一标记）
      - 每处变更上下各带 1–3 行未改动上下文作锚（入口强制校验，双折叠夹变更即拒）；
        文件首尾折叠可省
      - 多处修改合并为一个 snippet（多 hunk 合一），不带 <edit> 标签，只给片段本体
      - 实测规模档（2026-12-14）：1 hunk ≤~600 行、2 hunk ≤~320 行、3 hunk ≤~205 行内字节级可靠；
        超档可能静默漂移（APPLIED≠正确），务必配 check_cmd；~30KB 撞输出上限必挂
    check_cmd: 可选，调用方提供的验收命令（如 'ruff check . && pytest'），非零即回滚。
    revert_token: 可选撤销令牌（缺省空串＝普通 apply，不影响既有语义）——传最新 APPLIED
      头部返回的 revert_token 且 path 与该次相同 → 走撤销路（edit_snippet/check_cmd 被忽略），
      同文件锁内原子写回该次 apply 前字节，返回 REVERTED + 撤销 diff，token 单次有效（用后即清）。
      撤销拒绝覆盖 apply 后的外部修改：现文件与该次写盘字节不一致即拒，现文件原样保留。
      仅内存态：server 重启全部失效；容量 64 条 FIFO＋字节预算逐出（大文件 token 可能即刻失效）。
      未知/已用/路径不符一律统一拒（不枚举有效 token，防探测）。
    返回统一带 [apply-edit-mcp] 前缀的 unified diff（超长头部截断并显式标记）+ 验收结果；
    失败时原文件字节不变。每次调用向 stderr 写一行审计（ts/dur/path/check_cmd/outcome）。
    连续失败按 apply-edit skill 路由表回退原生 edit 或整文件重写，勿原样重试。
    """
    t0 = time.monotonic()
    try:
        result = _revert(path, revert_token) if revert_token else _apply_edit(path, edit_snippet, check_cmd)
    except Exception:  # 异常逃逸也留痕（契约＝每次调用一行），落痕后原样上抛
        _audit(path, check_cmd, "ERROR", time.monotonic() - t0)
        raise
    outcome = next(
        (k for k in ("APPLY FAILED", "CHECK FAILED", "CRITICAL", "NOOP", "REVERTED", "APPLIED") if result.startswith(k)),
        "UNKNOWN",
    )
    _audit(path, check_cmd, outcome, time.monotonic() - t0)
    return f"[apply-edit-mcp] {result}"


def _apply_edit(path: str, edit_snippet: str, check_cmd: str) -> str:
    """apply_edit 实现体；前缀与审计在外层薄壳统一加，保证所有出口无遗漏。"""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return f"APPLY FAILED: 文件不存在 {p}"
    if not edit_snippet.strip():
        return "APPLY FAILED: edit_snippet 为空"
    host = urlparse(BASE_URL).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1") and os.environ.get("APPLY_ALLOW_REMOTE") != "1":
        return (
            f"APPLY FAILED: APPLY_BASE_URL 指向非本机 {host}，会把文件全文外发；"
            "确认风险后设 APPLY_ALLOW_REMOTE=1，或改回本地端点"
        )
    try:
        raw = p.read_bytes()
        original = raw.decode("utf-8")  # 字节解码，保留 CRLF，不做 universal-newlines 归一
    except (UnicodeDecodeError, OSError) as e:
        return f"APPLY FAILED: 读取失败 {e}"
    for tok in ("<|im_start|>", "<|im_end|>"):
        # 控制符在服务端按特殊 token 解析，会提前终止 user 轮、重组手拼 prompt（复读/错写风险）
        if tok in original or tok in edit_snippet:
            return (
                f"APPLY FAILED: 内容含 chatml 控制符 {tok}，会被服务端截断重组 prompt；"
                "请改用原生小段编辑"
            )

    edit_snippet = normalize_folds(edit_snippet, original)  # 折叠标记入口归一：变体 canonicalize 后统一走校验/推理/锚定

    missing_ctx = context_missing(original, edit_snippet)  # 入口拦：省一次注定复读的推理
    if missing_ctx:
        shown = [
            repr(g[:3] + ([f"...（组共 {len(g)} 行）"] if len(g) > 3 else []))
            for g in missing_ctx
        ]
        return (
            "APPLY FAILED: edit_snippet 缺上下文行（入口校验，未调推理）：折叠标记之间的内容组"
            "不含任何原文行，合并注定复读原文。违规组: " + "; ".join(shown)
            + "。修复指导：变更处两侧各带 1–3 行原文行（上下文行），形如 折叠行/上下文行/变更行/上下文行/折叠行。"
            "豁免：文件首尾折叠可省，触及首尾的组不受此限。"
        )

    with _lock_for(str(p)):  # 同文件串行，防并发丢失更新/回滚互抹
        try:
            response = request_merge(original, edit_snippet)
        except APIConnectionError as e:
            # 连接错误＝后端可能已死：复核探活（按需拉起一次）；仍死→武装自杀让前台见断连
            alive = backend_alive()
            if not alive and APPLY_START_CMD:
                _try_start_backend()
                alive = backend_alive(attempts=6)  # 尝试后必复探：拉起在途/卫哨一次性都不短路探活，防并发败者误自杀
            if alive:
                return f"APPLY FAILED: 推理服务错误 APIConnectionError: {e}"
            _arm_fatal_exit()
            return (
                "APPLY FAILED: 推理服务不可达，本进程即将退出以让前台呈现连接断开；本轮请改走原生 edit/整文件重写"
            )
        except Exception as e:  # 推理服务不可用等，干净失败
            return f"APPLY FAILED: 推理服务错误 {type(e).__name__}: {e}"

        merged = extract_code(response)
        if merged is None:
            return "APPLY FAILED: 模型输出未含 <code> 包装（可能超长被截断），原文件未改动"
        missing = anchor_missing(merged, edit_snippet)
        if missing:  # 复读原文/漏改在写盘前拦下，杜绝静默假成功
            return (
                "APPLY FAILED: 合并结果缺失 snippet 锚定行（按序子序列校验未过），原文件未改动。缺失行: "
                + repr(missing)
            )
        # ---- 模型退化输出三门（ag-92ec93）：回显泄漏/丢头尾/半文件，均在写盘前干净失败 ----
        orig_lines = original.splitlines()
        merged_lines = merged.splitlines()
        orig_set = set(orig_lines)
        leaks = [ln for ln in merged_lines if FOLD_LINE_RE.match(ln) and ln not in orig_set]
        if leaks:  # 原文自带的字面折叠行（同形守卫语义）不算泄漏
            return (
                "APPLY FAILED: 合并结果泄漏折叠标记（模型回显 snippet 本体，折叠行未展开进合并结果）。"
                f"泄漏行: {leaks[:3]!r}。改道提示：改用小段原生编辑。"
            )
        # 激活范围：折叠 snippet 且非纯删除（组全空＝纯删除豁免）；非折叠 snippet 组恒空＝三门全不激活
        groups = _fold_groups(edit_snippet)
        if groups and any(any(ln.strip() for ln in g) for g in groups):
            snippet_lines = edit_snippet.splitlines()
            # 头门：首行折叠＝原文首行必被折叠保留，严格相等无或分支（换首行请勿折叠头部）
            if snippet_lines[0].strip() == FOLD_MARK and (not merged_lines or merged_lines[0] != orig_lines[0]):
                return (
                    "APPLY FAILED: 合并结果丢失折叠头部（snippet 首行折叠＝原文首行必保留在合并结果首行），"
                    "疑似静默截断，原文件未改动"
                )
            if snippet_lines[-1].strip() == FOLD_MARK:
                # 末内容行与 anchor_missing 锚行同口径：非空非折叠行
                last_content = next(
                    (ln for ln in reversed(snippet_lines) if ln.strip() and ln.strip() != FOLD_MARK), None
                )
                # 或分支只承载末行被替换的合法场景；替换行与原文某行逐字巧合会被误拒，极端副作用可接受
                tail_ok = bool(merged_lines) and (
                    merged_lines[-1] == orig_lines[-1]
                    or (last_content is not None and merged_lines[-1] == last_content and last_content not in orig_set)
                )
                if not tail_ok:
                    return (
                        "APPLY FAILED: 合并结果丢失折叠尾部（snippet 尾行折叠＝原文尾行或替换后的末内容行必保留），"
                        "疑似静默截断，原文件未改动"
                    )
            if len(merged_lines) * 2 < len(orig_lines):
                return (
                    f"APPLY FAILED: 合并结果疑似半文件（{len(merged_lines)} 行×2 < 原文 {len(orig_lines)} 行，"
                    "折叠 snippet 下中段大块被静默丢弃）。大幅删减请改用整文件重写"
                )
        if merged == original:
            return "NOOP: 合并结果与原文件逐字一致"

        # 冲突标记反射（双向）：任何方向残留 <<< 或 >>> → 干净失败；孤立 ======= 仅在
        # 原文为冲突态（武装）时视为残留。文档演示类标记请走小段原生编辑。
        if RESIDUE_RE.search(merged) and (ARM_RE.search(merged) or ARM_RE.search(original)):
            return (
                "APPLY FAILED: 合并结果仍残留冲突标记（<<<<<<< / >>>>>>>，或冲突态下的 =======）。"
                "请给出完全消解冲突后的完整内容重试；确需保留此类标记示例（如文档演示），改用小段原生编辑。"
            )

        diff = make_diff(p.name, original, merged)
        post = merged.encode("utf-8")  # 与 atomic_write 同源：撤销路外部修改复核的基准字节
        try:
            if p.read_bytes() != raw:  # 推理期间被外部修改，拒绝基于陈旧原文覆盖
                return "APPLY FAILED: 文件在编辑期间被外部修改，原样保留外部版本，请重读后再试"
            atomic_write(p, post)
        except OSError as e:
            return f"APPLY FAILED: 写盘失败 {e}（原子写，原文件未受影响）"

        if check_cmd:
            try:
                proc = subprocess.run(
                    check_cmd, shell=True, cwd=p.parent,
                    capture_output=True, timeout=CHECK_TIMEOUT,  # bytes 捕获，防非 UTF-8 输出炸回滚
                )
                ok = proc.returncode == 0
                output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                # shortcut: 超时仅杀 shell 本体，孙进程可能泄漏；生产化时改进程组 kill
                ok, output = False, f"check_cmd 超时（{CHECK_TIMEOUT}s）"
            if not ok:
                try:
                    atomic_write(p, raw)  # 回滚写字节原文
                except OSError as e:
                    return f"CRITICAL: 验收失败且回滚写盘出错 {e}，请立即人工核对 {p}\n{clip_head(diff)}"
                return f"CHECK FAILED: 已回滚，原文件字节不变\n--- 验收输出 ---\n{clip_tail(output)}\n--- 被回滚的 diff ---\n{clip_head(diff)}"

        # APPLIED 头部组装：无 check_cmd 且变更行 >20 → 醒目警告替换原文案；非折叠 snippet
        # 内容行 >40 → advisory（纯提示，不影响判拒）。40/20 为单次合并实测可靠阈值。
        head = f"APPLIED{'，验收通过' if check_cmd else '（未提供 check_cmd，请主模型评审下方 diff）'}"
        if not check_cmd:
            # 变更行数＝删除+新增，用与 make_diff 同源的 SequenceMatcher opcode 计数（keepends=True
            # 与 make_diff 的切行逐字一致）：行前缀启发式会被 `--`/`++` 开头内容行误判为 diff 头漏计；
            # 无 keepends 则换行符改写（CRLF→LF）整文件会被计 0
            changed = sum(
                (i2 - i1) + (j2 - j1)
                for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
                    None, original.splitlines(keepends=True), merged.splitlines(keepends=True)
                ).get_opcodes()
                if tag != "equal"
            )
            if changed > 20:
                head = f"APPLIED\n⚠ 未提供 check_cmd：本改动约 {changed} 行无验收网，强烈建议带 check_cmd 重发或立即逐行评审"
        if FOLD_MARK not in edit_snippet:
            n_lines = sum(1 for ln in edit_snippet.splitlines() if ln.strip())
            if n_lines > 40:
                head += f"\n提示：snippet 未折叠且内容 {n_lines} 行——40 行为单次合并实测可靠上限，建议拆多次顺序 apply"
        tok = _store_pre_image(p, raw, post)  # APPLIED 才产 token：CHECK FAILED/NOOP/失败路不入表
        return f"{head}\nrevert_token={tok}（撤销：同 path 传 revert_token 重调）\n{clip_head(diff)}"


def main() -> None:
    alive = backend_alive(attempts=6) or (APPLY_START_CMD and _try_start_backend() and backend_alive(attempts=6))
    if not alive:
        sys.stderr.write(f"[apply-edit-mcp] 后端不可达 {BASE_URL}，MCP 拒绝启动（可设 APPLY_START_CMD=<拉起命令>，探针死时按需拉起一次；或 ./serve.sh start）\n")
        sys.exit(1)
    mcp.run()


if __name__ == "__main__":
    main()
