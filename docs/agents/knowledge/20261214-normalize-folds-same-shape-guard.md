# normalize_folds 折叠标记归一的同形守卫：规范化不得吞引用内容行（2026-12-14）

## 背景
ag-d32d64 在 `_apply_edit` 入口加 `normalize_folds`：把 `# ... existing code ...`、
`/* ... existing code ... */`、带缩进前缀的折叠标记变体行 canonicalize 为字面量
`// ... existing code ...`（保留缩进），使模型产出的杂形 snippet 统一走协议校验/推理/锚定。

## 坑位（round1 终闸 B 册 warning）
行级 canonicalize 与锚定执法冲突：被归一的行退出 `anchor_missing` 锚集、从
`context_missing` 组员变折叠豁免。原文恰好含变体形状字面行（记录本工具协议的
文档/模板/fixture）时，引用它的 snippet 会在送推理前被静默改写 `#`→`//`，
模型字面转录即写坏 Python 文件且无写盘前拦截。

## 收口：同形守卫
变体行与原文某行逐字相同 → 不改写。判据：折叠标记是「省略占位」，不会逐字
出现在原文；同形即引用的内容行，保持改动前的锚定执法语义。最坏情形从
静默变异退化为干净 APPLY FAILED（锚校验拦下，调用方换 canonical 标记重试）。

## 教训
- 入口规范化遇到「原文已有同形行」应让位给执法层：规范化只吃占位符，不吞引用。
- 正则 MULTILINE 行尾写 `\r?` 进匹配段，`re.sub` 会把 `\r` 消费掉丢 CRLF；
  要保留行尾结构用前瞻 `(?=\r?$)`。
- 拆块编辑（router 40 行阈值）容易丢原计划用例：提交前后测试计数必须单一口径对账。

## 代码指纹
server.py `FOLD_LINE_RE`（前瞻不消费 `\r`）、`normalize_folds(edit_snippet, original="")`
同形守卫、`_apply_edit` 入口 `normalize_folds(edit_snippet, original)`；
tests/test_apply.py `test_normalize_folds_same_shape_line_kept`、
`test_same_shape_content_line_survives_apply`。
