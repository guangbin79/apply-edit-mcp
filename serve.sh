#!/usr/bin/env bash
# 启动 Osmosis-Apply 推理服务（默认 GPU_PY 共享模式；C 构建为显式兜底）
# gated 模型需先 hf auth login 或 export HF_TOKEN=...
set -euo pipefail

PORT="${PORT:-9931}"
QUANT="${QUANT:-F16}"   # 显存紧张时 QUANT=Q4_K_M ./serve.sh（仅 C 构建在线模式有效）
WEB_DEPS="uvicorn fastapi pydantic-settings sse-starlette starlette-context diskcache jinja2 numpy"
PRINT=0; [ "${1:-}" = "--print-cmd" ] && PRINT=1   # --print-cmd：只打印解析结果不 exec（运维/验收两用）

# run：--print-cmd 时 %q 逐参引用打印（shell 可回放），否则 exec
run() { if [ "$PRINT" -eq 1 ]; then printf '%q ' "$@"; printf '\n'; else exec "$@"; fi; }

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
        exit 0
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
