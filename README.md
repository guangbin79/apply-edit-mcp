# apply-edit-mcp

忠实转录型代码编辑工具：主模型（如 GLM）产出 lazy edit snippet，本地 Osmosis-Apply-1.7B 负责把片段忠实合并进原文件。**转录无决策权，一切失败都是干净失败（原文件不变 + 明确报错）。**

## 架构

```
主模型 Agent
  ├─ 小编辑        → 原生 edit 工具
  ├─ 大文件/多hunk → apply_edit（本仓 MCP）→ llama.cpp:9931（Osmosis，GPU）
  │                    └─ check_cmd 非零 → 自动回滚
  └─ 非局部重构    → 整文件重写

硬路由（apply-edit-router 插件，与提示词路由并存）：
  原生 edit 超 40 行 / 同文件连续 2 次未命中 → 阻断并指引改派 apply_edit
  路由事件写 /tmp/opencode/apply-edit-router/log.jsonl（影子模式数据源）
  豁免 APPLY_ROUTER_OFF=1；插件改动须重启 opencode service 生效
```

## 安装

```bash
git clone <本仓> && cd apply-edit-mcp
./install.sh        # uv 安装命令 + skill 软链到 ~/.config/opencode/skills/
```

拷贝式安装 merge 后重跑 install.sh 时，命令前置 `UV_NO_CACHE=1` 绕过 uv wheel 缓存，确保装到最新代码而非陈旧缓存版本。

再把 `examples/mcp.json` 的 `mcp` 段**合并**进 `opencode.json`（勿覆盖既有配置）。

### 安装推理服务（默认 GPU_PY：llama_cpp.server 共享模式，零系统安装）

默认路线用 CUDA 版 llama_cpp wheel（自带 libggml-cuda + runtime，无需系统 toolkit）。serve.sh 按优先级解析 wheel 源（解析结果经 stderr 提示，`--print-cmd` 可查看）：① `.gpu-venv` 内已有可用 llama_cpp（import 实证，悬空 symlink 不算）→ 直接用；② 共享源软链复用 `~/silicon-memory/server/venv/lib/python3.*/site-packages/llama_cpp`（机会性借用，非硬依赖）；③ 自装成为所有者：默认取项目间共享轮子缓存 `~/.local/backups/llama_cpp_python-*.whl`（`GPU_WHEEL=<whl 路径或 URL>` 可覆盖）`uv pip install` 进 `.gpu-venv`；④ 全无 → 落 C 兜底（CPU 基线）。

所有者/借用者语义（与 silicon-memory install.sh 4b 同构）：谁先装谁物理持有 CUDA wheel（缓存于 `~/.local/backups/` 供项目间共享），后装方经 serve.sh 借用（②软链/③自装），双向同构。

```bash
./serve.sh             # 默认 GPU_PY 模式：Q4_K_M 全层卸载，约 1.7GB 显存，端口 9931（gguf 需提前就位：从 gated 仓库下载或拷贝至 ~/.cache/llama-models/osmosis-mcp-1.7b.Q4_K_M.gguf，或 MODEL_PATH=/path/to.gguf 指定）
./serve.sh --print-cmd # 只打印最终解析出的命令，不启动（运维/验收两用）
```

```bash
# ② 共享源路径下 serve.sh 首次运行自动按此配方创建 .gpu-venv（幂等；venv python 版本跟随 wheel，漂移自动重建）：
uv venv .gpu-venv --python 3.12
ln -sfn ~/silicon-memory/server/venv/lib/python3.12/site-packages/llama_cpp .gpu-venv/lib/python3.12/site-packages/llama_cpp
uv pip install --python .gpu-venv/bin/python uvicorn fastapi pydantic-settings sse-starlette starlette-context diskcache jinja2 numpy
```

llama_cpp.server 与 C 版 llama-server 的差异/坑：**无 `/health` 端点**（就绪探针用 `/v1/models`）；**`n_ctx` 默认 2048**（模型训练 40960，不调大则大文件 400）；显存约 1.7GB（Q4_K_M + n_ctx 16384），可与 silicon-memory 常驻模型共存。

### 兜底：C 构建 llama-server（CPU 基线）

①②③ wheel 源均无、显式 `C_BUILD=1` 或本地 gguf 缺失时走此路径（stderr 会打 CPU 基线警告）：

```bash
# 任选其一安装 llama.cpp（需 CUDA 构建以用 GPU）
# Arch: sudo pacman -S llama.cpp ；或源码 cmake -B build -DGGML_CUDA=ON && cmake --build build
hf auth login          # Osmosis-Apply-1.7B 是 gated 仓库，需接受条件（仅首次下载需要）
C_BUILD=1 ./serve.sh   # 在线 -hf 模式：F16 GPU 全量卸载，约 4GB 显存，端口 9931（需 OpenSSL 构建 + HF_TOKEN）
# 显存紧张：QUANT=Q4_K_M C_BUILD=1 ./serve.sh（约 1.2GB；QUANT 仅在线模式有效）
# 新机器免 token：MODEL_PATH=/path/to.gguf C_BUILD=1 ./serve.sh（拷贝 gguf 即可，Apache-2.0 可自由拷贝）
#   MODEL_PATH 模式默认纯 CPU；GPU 构建下用 GPU_LAYERS=99 MODEL_PATH=... C_BUILD=1 ./serve.sh 启用 GPU
```

### 服务管理（serve.sh 子命令，便携 bash+coreutils，无 systemd 依赖）

```bash
./serve.sh run             # 前台 supervisor：解析后端命令并看护；崩溃在 crash.log 记单行 [crash]（exit/signal/cmd），绝不自动重启
./serve.sh start           # 后台拉起 run（nohup+disown）；存活幂等返回，陈旧 pidfile 自动清理，start.lock 互斥防并发双开
./serve.sh stop            # TERM→至多等 5s→KILL 兜底，确认 supervisor 与后端均死后才清 pidfile
./serve.sh status          # running pid=N / stopped ＋ 最近一条 [crash] 记录
```

状态目录 `$SERVE_STATE_DIR`（缺省 `~/.local/state/apply-edit-serve/`）：`backend.log`（后端输出）、`backend.pid`、`serve.pid`、`serve.log`（supervisor 后台日志）、`crash.log`（崩溃原因）。`run`/`start` 支持 `-- <shell命令>` 覆盖为自定命令（测试缝/自定义后端）。

## 使用协议

- 输入：`path`（绝对路径）+ `edit_snippet`（`// ... existing code ...` 折叠 + 上下文锚定行，详见 skill）+ 可选 `check_cmd`
- 输出：`APPLIED` + unified diff（主模型应过目；超长仅显示头部并带 `[截断：…]` 标记）；或 `APPLIED` 外的 `NOOP`（逐字一致）；或 `APPLY FAILED` / `CHECK FAILED`（**原文件字节不变**，原子写 + 字节级回滚保证）
- 转录零改写：换行、空白、CRLF 逐字保留，工具不做任何归一化
- `check_cmd` 由**调用方**提供本项目的验收命令，工具自身不含任何项目 lint/测试知识（避免与 harness 既有门禁逻辑漂移）；check 输出非 UTF-8 时容错解码，不影响回滚
- 信任边界：`path` 无工作区约束（调用方负责，勿指敏感文件）；同文件调用串行化，编辑期间被外部修改会干净失败而非覆盖

环境变量：`APPLY_BASE_URL`、`APPLY_MODEL`、`APPLY_MAX_TOKENS`（默认 8192）、`APPLY_CHECK_TIMEOUT`（默认 120s）、`APPLY_ALLOW_REMOTE`（默认关：BASE_URL 指向非本机时拒绝执行——**远端端点会收到文件全文**，确认风险后设 `=1`）、`APPLY_START_CMD`（后端死时按需拉起一次的 shell 命令，如 `serve.sh start`；30s 超时，每进程至多一次，不做自动重启）。

## 适用场景与反模式

**判据**（三条满足二即用）：①决策与转录可分离（GLM 先定改成什么）②单文件多处修改或跨文件同构修改 ③失败可机械检测（测试/grep/构建会红）。

| 推荐场景 | 典型形态 |
|---|---|
| 依赖升级适配 | 读 changelog → 按新 API 改 N 个文件调用点 |
| 批量埋点 / 日志插入 | N 个函数出入口统一格式 |
| license header 注入 | 文件首行即锚点 |
| i18n 文案落地 | 译文表 → 保格式转录 |
| 配置多段调参 | yaml/toml 结构化锚点 |
| 小规模 API 迁移 | 旧调用 → 新调用逐文件应用 |
| git 冲突合并 | 多冲突块消解 + 标记残留自动门（见 SKILL 契约） |

**反模式**（详见 SKILL）：深度逻辑设计（GLM 直接写）、探索性试错（会话内定稿再转录）、≤20 行单点改（原生 edit）、大规模结构性重构（整文件重写）。

## 测试与分阶段上线

```bash
uv run --with pytest pytest -q     # 单元测试（mock 推理后端）
uv run python tests/e2e_live.py    # 端到端（需 serve.sh 已启动；真实模型转录+断言验收）
```

实测基线（2026-12-11，RTX 5070 机器）：GPU（Q4_K_M 全层卸载）255 tok/s、单次 apply 约 5–7 秒；CPU 构建 39 tok/s。官方 binary_search 样例一次通过。
注意：llama-server 的 Qwen3 模板会把输出划进 `reasoning_content`，server.py 已做双通道兼容；本地客户端 `trust_env=False` 不读代理 env。

1. **离线 A/B**：收集 20 次真实编辑（含 1 个大文件多 hunk 难例），Osmosis vs Relace Apply 3 vs 原生 edit，指标 = 编译/测试一次通过率
2. **影子模式**：apply 跑但不落盘，与原生 edit 结果比对，攒成功率
3. **生产**：成功率 ≥95% 开放；<90% 拆除回退

## 已知限制

- **双折叠退化**：纯变更行夹双折叠（`// ... existing code ...` 变更行 `// ... existing code ...`，无上下文行）已证模型复读原文输出假合并——服务端锚定校验会干净失败拦截；变更处上下各带 2–3 行未改动上下文
- 输出超过 `APPLY_MAX_TOKENS` 会截断为干净失败，大文件请拆 hunk 或整文件重写
- **单次合并可靠上限约 40 行量级**（1.7B Q4 实测：42 行结构化插入两次产生残段；40 行阈值无意中就是该包络）——更大的插入拆成多次顺序 apply，或整文件重写
- check 超时仅杀 shell 本体，孙进程可能泄漏（`shortcut` 注释，生产化改进程组 kill）
- 原子写 + 同文件锁覆盖进程内并发；外部进程在落盘与回滚之间写入的残留竞态不防（调用方纪律兑底）
- Osmosis 的公开分数（commitpackft exactness 0.980）是专项口径，对本项目的迁移性必须 A/B 验证

## 路线图（触发条件驱动，不提前实现）

- **显存分时**（参考 silicon-memory ModelSlot 思想）：serve.sh 当前常驻 ~4GB。若与其他本地模型争卡实测 OOM，再加 lazy 加载 + 空闲驱逐（首次请求拉起 llama-server、闲置自动退出）。本仓是进程外服务拓扑，silicon-memory 的 CUDA 熔断/INFER_LOCK 属 in-process llama.cpp 并发问题，不需照搬；其 fail-open 语义已由「APPLY FAILED → 回退原生 edit」路由承接
