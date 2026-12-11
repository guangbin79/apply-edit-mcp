# apply-edit-mcp

忠实转录型代码编辑工具：主模型（如 GLM）产出 lazy edit snippet，本地 Osmosis-Apply-1.7B 负责把片段忠实合并进原文件。**转录无决策权，一切失败都是干净失败（原文件不变 + 明确报错）。**

## 架构

```
主模型 Agent
  ├─ 小编辑        → 原生 edit 工具
  ├─ 大文件/多hunk → apply_edit（本仓 MCP）→ llama.cpp:9931（Osmosis，GPU）
  │                    └─ check_cmd 非零 → 自动回滚
  └─ 非局部重构    → 整文件重写
```

## 安装

```bash
git clone <本仓> && cd apply-edit-mcp
./install.sh        # uv 安装命令 + skill 软链到 ~/.config/opencode/skills/
```

再把 `examples/mcp.json` 的 `mcp` 段**合并**进 `opencode.json`（勿覆盖既有配置）。

### 安装推理服务（llama.cpp）

```bash
# 任选其一安装 llama.cpp（需 CUDA 构建以用 GPU）
# Arch: sudo pacman -S llama.cpp ；或源码 cmake -B build -DGGML_CUDA=ON && cmake --build build
hf auth login          # Osmosis-Apply-1.7B 是 gated 仓库，需接受条件
./serve.sh             # F16 GPU 全量卸载，约 4GB 显存，端口 9931
# 显存紧张：QUANT=Q4_K_M ./serve.sh（约 1.2GB）
```

## 使用协议

- 输入：`path`（绝对路径）+ `edit_snippet`（`// ... existing code ...` 折叠 + 上下文锚定行，详见 skill）+ 可选 `check_cmd`
- 输出：`APPLIED` + unified diff（主模型应过目）；或 `APPLY FAILED` / `CHECK FAILED`（文件保证未动）
- `check_cmd` 由**调用方**提供本项目的验收命令，工具自身不含任何项目 lint/测试知识（避免与 harness 既有门禁逻辑漂移）

环境变量：`APPLY_BASE_URL`、`APPLY_MODEL`、`APPLY_MAX_TOKENS`（默认 8192）、`APPLY_CHECK_TIMEOUT`（默认 120s）。

## 测试与分阶段上线

```bash
uv run --with pytest pytest -q     # 单元测试（mock 推理后端）
```

1. **离线 A/B**：收集 20 次真实编辑（含 1 个大文件多 hunk 难例），Osmosis vs Relace Apply 3 vs 原生 edit，指标 = 编译/测试一次通过率
2. **影子模式**：apply 跑但不落盘，与原生 edit 结果比对，攒成功率
3. **生产**：成功率 ≥95% 开放；<90% 拆除回退

## 已知限制

- 预检仅覆盖输出格式；锚定存在性深度校验（anchor-and-verify）待影子数据后升级（见 server.py `shortcut` 注释）
- 输出超过 `APPLY_MAX_TOKENS` 会截断为干净失败，大文件请拆 hunk 或整文件重写
- Osmosis 的公开分数（commitpackft exactness 0.980）是专项口径，对本项目的迁移性必须 A/B 验证
