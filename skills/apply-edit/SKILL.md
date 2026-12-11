---
name: apply-edit
description: 大文件/多 hunk 编辑时，产出 lazy edit snippet 并调用 apply_edit MCP 工具（Osmosis 转录）。小编辑仍用原生 edit 工具。
---

# apply-edit：编辑路由与格式契约

> 硬门禁并存：`apply-edit-router` 插件会在原生 edit 超 40 行或同文件连续 2 次未命中时**强制阻断并改派本工具**（APPLY_ROUTER_OFF=1 豁免）。被拦不是故障，按本契约改走 apply_edit 即可。

## 路由规则（先选工具，再写内容）

| 编辑形态 | 工具 |
|---|---|
| ≤20 行、单点、精确字符串可定位 | 原生 `edit` 工具（默认） |
| 大文件、多处修改、exact-match 反复失败 | **`apply_edit`**（本工具） |
| 非局部重构、过半内容要变 | 直接整文件重写，不用 apply |
| 连续 2 次 APPLY FAILED | 本文件本轮停用 apply，回退原生 edit 或重写 |

## edit_snippet 格式（Osmosis 协议，严格遵守）

1. 未改动的行一律折叠为字面量 `// ... existing code ...`（任何语言都用这个标记）
2. 每处变更**上下各带 2–3 行未改动的上下文**作锚定；文件首尾可省
3. 缩进/空白与最终文件完全一致；不要输出不会出现在最终文件里的行
4. 多处修改合并在一个 snippet 里，形如 unified diff 的紧凑版
5. 不要包 `<edit>` 标签（工具会自动包装），只给片段本体

## 调用约定

- `path` 用绝对路径；**尽量带 `check_cmd`**（调用方项目的验收命令，如 `ruff check <file>`、`bash -n <file>`、项目测试），工具会在非零时自动回滚
- 信任边界：`path` 无工作区约束，指向哪里由你负责，勿指敏感文件；`check_cmd` 以 shell 执行，只放 lint/测试类命令
- 返回以 `APPLIED` 开头：读一遍返回的 diff 确认转录无偏移，再继续（diff 超长时仅显示头部并带 `[截断：…]` 标记，完整变更以文件/git diff 为准）
- 转录零改写：换行/空白/CRLF 逐字保留；`NOOP` 表示合并结果与原文件逐字一致，若你意图仅改首尾换行而收到 NOOP，说明模型没产出该变更
- 返回 `APPLY FAILED` / `CHECK FAILED`：文件保证字节不变；按路由表回退，**不要原样重试第三次**
