#!/usr/bin/env bash
# 启动 Osmosis-Apply 推理服务（默认 GPU_PY 共享模式；C 构建为显式兜底）
# gated 模型需先 hf auth login 或 export HF_TOKEN=...
# 子命令：run [-- <shell命令>] 前台 supervisor｜start [-- ...] 后台拉起｜stop｜status；无参＝原前台直启
set -euo pipefail

PORT="${PORT:-9931}"
QUANT="${QUANT:-F16}"   # 显存紧张时 QUANT=Q4_K_M ./serve.sh（仅 C 构建在线模式有效）
WEB_DEPS="uvicorn fastapi pydantic-settings sse-starlette starlette-context diskcache jinja2 numpy"
PRINT=0; [ "${1:-}" = "--print-cmd" ] && PRINT=1   # --print-cmd：只打印解析结果不 exec（运维/验收两用）
STATE_DIR="${SERVE_STATE_DIR:-$HOME/.local/state/apply-edit-serve}"

SUB="${1:-}"; OVERRIDE=""
if [ "$SUB" = "run" ] || [ "$SUB" = "start" ]; then shift; [ "${1:-}" = "--" ] && { shift; OVERRIDE="$*"; }; fi   # -- 后为自定 shell 命令（测试缝）

CMD=(); run() { CMD+=("$@"); }   # 解析收集：--print-cmd 打印／无参 exec／run 交 supervise（见 dispatch）

gpu_ensure_venv() {  # $1=版本（如 3.12）；已有 venv 版本漂移则重建，防 stale venv 启动必炸
    if [ ! -x .gpu-venv/bin/python ] || [ "$(.gpu-venv/bin/python -c 'import sys; print("%d.%d" % sys.version_info[:2])')" != "$1" ]; then
        rm -rf .gpu-venv
        uv venv .gpu-venv --python "$1"
    fi
}

gpu_ensure_deps() {  # web 层依赖齐全即跳过（幂等、离线友好）
    .gpu-venv/bin/python -c 'import uvicorn,fastapi,pydantic_settings,sse_starlette,starlette_context,diskcache,jinja2,numpy' 2>/dev/null \
        || uv pip install --python .gpu-venv/bin/python $WEB_DEPS
}

# run 子命令族（bash+coreutils 便携）
dispatch() {  # 解析收口：--print-cmd 打印／run 看护／其余 exec，必有出口
    if [ "$PRINT" -eq 1 ]; then printf '%q ' "${CMD[@]}"; printf '\n'; exit 0; fi
    if [ "$SUB" = "run" ]; then supervise "${CMD[@]}"; exit 0; fi
    exec "${CMD[@]}"
}

supervise() {  # 前台看护 $@=后端命令字：输出入 backend.log；非零退出单行记 crash.log＋tail 日志；绝不自动重启
    mkdir -p "$STATE_DIR"
    "$@" >>"$STATE_DIR/backend.log" 2>&1 &
    local pid=$! rc=0 sig="-" cmd
    printf '%s\n' "$pid" >"$STATE_DIR/backend.pid"
    wait "$pid" || rc=$?
    rm -f "$STATE_DIR/backend.pid"
    if [ "$rc" -ne 0 ]; then
        [ "$rc" -gt 128 ] && sig=$(kill -l $((rc - 128)) 2>/dev/null) || sig="-"
        cmd="$*"; cmd=${cmd//$'\n'/ }   # 压单行防 crash.log 拆行
        printf '[crash] ts=%s exit=%d signal=%s cmd=%s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$rc" "$sig" "$cmd" >>"$STATE_DIR/crash.log"
        tail -20 "$STATE_DIR/backend.log" >&2
    fi
    return "$rc"
}

cmd_start() {  # nohup 后台拉起 run；存活幂等；陈旧 pidfile 清理；start.lock 互斥＋残锁自愈（持有者已死即夺）
    mkdir -p "$STATE_DIR"
    local spid="" n=0 lpid=""
    while ! mkdir "$STATE_DIR/start.lock" 2>/dev/null; do
        lpid=$(pid_of "$STATE_DIR/start.lock/holder") || lpid=""
        if [ -n "$lpid" ] && ! alive "$lpid"; then rm -rf "$STATE_DIR/start.lock"; else echo "serve.sh: start.lock 被占（并发 start？持有者不明可查 start.lock/holder），放弃" >&2; exit 1; fi   # 持有者死才夺；缺失=在途窗口，拒启防拆活锁
    done
    printf '%s\n' "$$" >"$STATE_DIR/start.lock/holder"
    if [ -f "$STATE_DIR/serve.pid" ]; then
        spid=$(pid_of "$STATE_DIR/serve.pid") || spid=""
        if alive "$spid"; then
            echo "serve.sh: supervisor 已存活 pid=$spid，幂等返回"
            rm -rf "$STATE_DIR/start.lock"
            return 0
        fi
        rm -f "$STATE_DIR/serve.pid"   # 陈旧 pidfile（进程已死）
    fi
    if [ -n "$OVERRIDE" ]; then set -- run -- "$OVERRIDE"; else set -- run; fi   # run 子进程自解析，父进程不做 GPU prep
    nohup bash "$0" "$@" >>"$STATE_DIR/serve.log" 2>&1 &
    disown
    spid=$!
    printf '%s\n' "$spid" >"$STATE_DIR/serve.pid"
    n=0; while [ ! -f "$STATE_DIR/backend.pid" ] && [ "$n" -lt 30 ]; do sleep 0.1; n=$((n + 1)); done   # 等 run 落 backend.pid（防验收竞态，至多 3s）
    echo "serve.sh: 已后台拉起 supervisor pid=$spid（日志 $STATE_DIR/serve.log）"
    rm -rf "$STATE_DIR/start.lock"   # 含 holder 文件，rmdir 不适用
}

pid_of() { local v; v=$(cat "$1" 2>/dev/null || true); case "$v" in ''|*[!0-9]*) return 1;; esac; printf '%s\n' "$v"; }   # pidfile 只认纯数字，防垃圾/-1 进 kill
PS_STAT=0; ps -o stat= -p $$ >/dev/null 2>&1 && PS_STAT=1   # busybox ps 无 -p→回退 kill -0（zombie 盲区仅限该环境）
alive() { local p st; for p in "$@"; do if [ -n "$p" ]; then if [ "$PS_STAT" = 1 ]; then st=$(ps -o stat= -p "$p" 2>/dev/null | tr -d " \t"); if [ -n "$st" ] && [ "${st#Z}" = "$st" ]; then return 0; fi; else kill -0 "$p" 2>/dev/null && return 0; fi; fi; done; return 1; }   # Z(zombie) 视为死亡

cmd_stop() {  # TERM supervisor→TERM backend→至多 5s→KILL 兜底→均确认死后才清 pidfile
    local spid="" bpid="" p n=0 lpid=""
    [ -f "$STATE_DIR/serve.pid" ] && spid=$(pid_of "$STATE_DIR/serve.pid") || spid=""
    [ -f "$STATE_DIR/backend.pid" ] && bpid=$(pid_of "$STATE_DIR/backend.pid") || bpid=""
    for p in "$spid" "$bpid"; do if alive "$p"; then kill -TERM "$p" 2>/dev/null || true; fi; done
    while alive "$spid" "$bpid" && [ "$n" -lt 50 ]; do sleep 0.1; n=$((n + 1)); done   # TERM 后至多 5s
    for p in "$spid" "$bpid"; do if alive "$p"; then kill -KILL "$p" 2>/dev/null || true; fi; done   # KILL 兜底
    n=0; while alive "$spid" "$bpid" && [ "$n" -lt 50 ]; do sleep 0.1; n=$((n + 1)); done
    for p in "$spid" "$bpid"; do   # 确认均已死才动 pidfile
        if alive "$p"; then echo "serve.sh: pid $p 仍未死亡，保留 pidfile 供排查" >&2; exit 1; fi
    done
    rm -f "$STATE_DIR/serve.pid" "$STATE_DIR/backend.pid"
    lpid=$(pid_of "$STATE_DIR/start.lock/holder") || lpid=""
    if [ -n "$lpid" ] && ! alive "$lpid"; then rm -rf "$STATE_DIR/start.lock"; fi   # 持有者死才清；缺失/在途保
    echo "serve.sh: 已停止"
}

cmd_status() {
    local spid=""
    [ -f "$STATE_DIR/serve.pid" ] && spid=$(pid_of "$STATE_DIR/serve.pid") || spid=""
    if alive "$spid"; then echo "running pid=$spid"; else echo "stopped"; fi
    [ -f "$STATE_DIR/crash.log" ] && grep '^\[crash\]' "$STATE_DIR/crash.log" | tail -1 || true   # 最近一条崩溃
}

# 不依赖后端解析的路径先行短路：stop/status（未装 llama.cpp 也要能停/查）、start（子进程自解析）、run -- 测试缝
case "$SUB" in
    stop) cmd_stop; exit ;;
    status) cmd_status; exit ;;
esac
if [ "$SUB" = "start" ]; then cmd_start; exit; fi
if [ -n "$OVERRIDE" ]; then supervise bash -c "$OVERRIDE"; exit 0; fi   # set -e 下非零即带码退出

# 默认路线 GPU_PY：wheel 源三级探测（解析结果 stderr 可见）——① .gpu-venv 内已有可用 llama_cpp（import 实证，悬空/损坏 symlink 不算）② 共享源软链复用（机会性借用，非硬依赖）③ 自装成为所有者：默认共享轮子缓存 ~/.local/backups/llama_cpp_python-*.whl（GPU_WHEEL 可覆盖）；全无落 C 兜底
GPU_KIND=none
if [ -x .gpu-venv/bin/python ] && .gpu-venv/bin/python -c 'import llama_cpp' 2>/dev/null; then
    GPU_KIND=have
    echo "GPU_PY wheel 源：.gpu-venv 内已有可用 llama_cpp" >&2
elif GPU_SRC=$(ls -d "$HOME"/silicon-memory/server/venv/lib/python3.*/site-packages/llama_cpp 2>/dev/null | head -1 || true) && [ -n "$GPU_SRC" ]; then
    GPU_KIND=shared
    echo "GPU_PY wheel 源：共享软链 $GPU_SRC" >&2
elif WHEEL="${GPU_WHEEL:-$(ls "$HOME"/.local/backups/llama_cpp_python-*.whl 2>/dev/null | head -1 || true)}" && [ -n "$WHEEL" ]; then
    GPU_KIND=wheel
    echo "GPU_PY wheel 源：自装（所有者）$WHEEL" >&2
fi

GGUF="${MODEL_PATH:-$HOME/.cache/llama-models/osmosis-mcp-1.7b.Q4_K_M.gguf}"
if [ "${C_BUILD:-}" != "1" ] && [ "$GPU_KIND" != "none" ]; then
    if [ ! -f "$GGUF" ]; then
        echo "GPU_PY 未找到本地 gguf（$GGUF），回落 C 构建路径" >&2
    else
        if [ "$PRINT" -eq 0 ]; then
            if [ "$GPU_KIND" = shared ]; then
                pyver=$(basename "$(dirname "$(dirname "$GPU_SRC")")")   # python3.x，venv 版本跟随 wheel
                gpu_ensure_venv "${pyver#python}"
                ln -sfn "$GPU_SRC" ".gpu-venv/lib/$pyver/site-packages/llama_cpp"
            elif [ "$GPU_KIND" = wheel ]; then { [ -x .gpu-venv/bin/python ] || uv venv .gpu-venv; } && uv pip install --python .gpu-venv/bin/python "$WHEEL"; fi
            gpu_ensure_deps
        fi
        run .gpu-venv/bin/python -m llama_cpp.server --model "$GGUF" \
            --n_gpu_layers -1 --n_ctx 16384 --host 127.0.0.1 --port "$PORT"
        dispatch
    fi
fi

# 兜底路线 C 构建 llama-server：无可用 wheel 源 / 显式 C_BUILD=1 / 本地 gguf 缺失
if [ "$PRINT" -eq 0 ] && ! command -v llama-server >/dev/null 2>&1; then
    echo "llama.cpp 未安装。见 README「安装推理服务」；GPU_PY 路线需 CUDA wheel（GPU_WHEEL= 指定）或共享源。" >&2
    exit 1
fi
echo "警告：C 构建为 CPU 基线 ~30 tok/s；GPU 需 CUDA wheel（silicon-memory）或 toolkit 重编" >&2
if [ -n "${MODEL_PATH:-}" ]; then
    # 本地文件模式：免 HF token（新机器拷贝 gguf 后用此路径）；CPU 构建勿设 GPU_LAYERS
    run llama-server -m "$MODEL_PATH" --port "$PORT" ${GPU_LAYERS:+-ngl "$GPU_LAYERS"}
else
    # -hf 在线模式：需要 HTTPS 支持的构建 + gated 模型需 HF_TOKEN
    run llama-server -hf "osmosis-ai/Osmosis-Apply-1.7B:${QUANT}" --port "$PORT" -ngl -1
fi
dispatch
