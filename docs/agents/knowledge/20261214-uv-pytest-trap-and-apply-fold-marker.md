# 坑位：uv run pytest 掉系统级 pytest + apply_edit 漏折叠标记整文件被替换（2026-12-14）

## 现象 1
`uv run pytest tests/ -q`（含本仓注册的 verify 命令）collection error：
`ModuleNotFoundError: No module named 'server'`——干净树同样复红，与代码 diff 无关。

## 根因 1
`.venv/bin` 里没有 pytest（pyproject 未声明 dev 依赖）→ `uv run pytest` 沿 PATH
掉到 `~/.local/bin/pytest`（系统 Python + 用户 site），项目可编辑安装只存在于
`.venv` → `import server`（py-modules=["server"]）找不到。

## 处置 1
跑测试用 README 等价命令 `uv run --with pytest pytest tests/ -q`
（uv 把 pytest 注入项目环境，`import server` 经 editable 安装解析）。
根治需在 pyproject 加 dev 依赖组（改动越出任务边界，留待后续）。

## 现象 2
apply_edit 落大段测试代码，snippet 首行直接给文件尾锚（无折叠标记）→
模型把片段当全文重写，241 行文件被替换成 88 行片段。

## 根因 2
Osmosis 协议要求未改动行折叠为字面量 `// ... existing code ...`；省略后模型
无从知道锚之前还有内容，按「文件=这些行」合并。

## 处置 2
snippet 首行补 `// ... existing code ...` 即正确追加。两次 CHECK FAILED 均
被 check_cmd 自动回滚、原文件字节不变——验收命令是 apply 链路的兜底保险，
大段编辑必须带 check_cmd（本仓用 `uv run --with pytest pytest tests/... -q`）。

## 教训
工具链假设要实证：注册的 verify 命令不等于可执行的验证路径，先在干净树跑一遍
再当真。apply_edit 的折叠标记不是装饰，是合并范围的边界声明。
