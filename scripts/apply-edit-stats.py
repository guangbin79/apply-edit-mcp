#!/usr/bin/env python3
"""apply-edit 遵循率统计：router 拦截事件 + apply_edit 审计 → 汇总。

用法: apply-edit-stats.py [router_log.jsonl] [audit.jsonl]
  缺省 router=/tmp/opencode/apply-edit-router/log.jsonl, audit=~/.local/state/apply-edit/audit.jsonl
口径（按 file/path 的 basename 关联——router 侧相对/绝对路径并存，basename 归一可对齐）:
  拦截数 = block-large + block-streak 事件数
  改派数 = 被拦文件的后续 apply_edit 调用数（audit 行 path 命中即计，不论成败）
  遵循率 = 改派数 / 拦截数
  成功率 = audit 中 APPLIED / audit 总调用
纯 stdlib；坏行跳过，统计容错。
"""
import json
import sys
from collections import Counter
from pathlib import Path

ROUTER_LOG = Path("/tmp/opencode/apply-edit-router/log.jsonl")
AUDIT_LOG = Path.home() / ".local" / "state" / "apply-edit" / "audit.jsonl"
BLOCK_KINDS = ("block-large", "block-streak")


def load_jsonl(p: Path) -> list[dict]:
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []  # 存在但不可读（权限/竞态删除）→ 视为空输入
    rows = []
    for ln in text.splitlines():
        try:
            row = json.loads(ln)
        except json.JSONDecodeError:
            pass  # 坏行不入统计
        else:
            if isinstance(row, dict):  # 合法 JSON 但非对象（null/数组/标量）同样不入
                rows.append(row)
    return rows


def key(path: str) -> str:
    return Path(path).name if isinstance(path, str) and path else ""


def stats(router: list[dict], audit: list[dict]) -> dict:
    intercepted = [e for e in router if e.get("kind") in BLOCK_KINDS]
    by_kind = Counter(e["kind"] for e in intercepted)
    files = {key(e.get("file", "")) for e in intercepted} - {""}
    reassigned = [a for a in audit if key(a.get("path", "")) in files]
    n_int, n_re, n_all = len(intercepted), len(reassigned), len(audit)
    n_ok = sum(1 for a in audit if a.get("outcome") == "APPLIED")
    return {
        "拦截数": n_int,
        "block-large": by_kind["block-large"],
        "block-streak": by_kind["block-streak"],
        "改派数": n_re,
        "遵循率": n_re / n_int if n_int else 0.0,
        "audit总调用": n_all,
        "APPLIED": n_ok,
        "成功率": n_ok / n_all if n_all else 0.0,
    }


def main(argv: list[str]) -> None:
    router = load_jsonl(Path(argv[1]) if len(argv) > 1 else ROUTER_LOG)
    audit = load_jsonl(Path(argv[2]) if len(argv) > 2 else AUDIT_LOG)
    s = stats(router, audit)
    print("== apply-edit 遵循率统计 ==")
    print(
        f"拦截数: {s['拦截数']}"
        f"（block-large {s['block-large']} / block-streak {s['block-streak']}）"
    )
    print(f"改派数: {s['改派数']}")
    print(f"遵循率: {s['遵循率']:.1%}（改派/拦截）")
    print(f"成功率: {s['成功率']:.1%}（APPLIED {s['APPLIED']}/{s['audit总调用']} audit 调用）")


if __name__ == "__main__":
    main(sys.argv)
