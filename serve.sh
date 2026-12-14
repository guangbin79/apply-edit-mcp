#!/usr/bin/env bash
# 启动 Osmosis-Apply 推理服务（默认 GPU_PY 共享模式；C 构建为显式兜底）
# gated 模型需先 hf auth login 或 export HF_TOKEN=...
set -euo pipefail

PORT="${PORT:-9931}"
QUANT="${QUANT:-F16}"   # 显存紧张时 QUANT=Q4_K_M ./serve.sh（仅 C 构建在线模式有效）
PRINT=0
if [ "${1:-}" = "--print-cmd" ]; then
    PRINT=1
fi

run() {  # --print-cmd 只打印解析出的命令不 exec（运维/验收两用）
    if [ "$PRINT" -eq 1 ]; then printf '%s\n' "$*"; else exec "$@"; fi
}

# 默认路线 GPU_PY：探测 silicon-memory venv 自带 CUDA 库的 llama_cpp wheel（glob，不写死小版本）
GPU_SRC=$(ls -d "$HOME"/silicon-memory/server/venv/lib/python3.*/site-packages/llama_cpp 2>/dev/null | head -1) || true
GGUF="${MODEL_PATH:-$HOME/.cache/llama-models/osmosis-mcp-1.7b.Q4_K_M.gguf}"

if [ "${C_BUILD:-}" != "1" ] && [ -n "$GPU_SRC" ]; then
    if [ ! -f "$GGUF" ]; then
        echo "GPU_PY 未找到本地 gguf（$GGUF），回落 C 构建路径" >&2
    else
        # .gpu-venv 幂等兜建（README「GPU 推理」配方：wheel 软链复用，venv python 版本跟随 wheel）
        pyver=$(basename "$(dirname "$(dirname "$GPU_SRC")")")   # python3.x
        site=".gpu-venv/lib/$pyver/site-packages"
        if [ "$PRINT" -eq 0 ]; then
            [ -x .gpu-venv/bin/python ] || uv venv .gpu-venv --python "${pyver#python}"
            mkdir -p "$site"
            ln -sfn "$GPU_SRC" "$site/llama_cpp"
            .gpu-venv/bin/python -c 'import llama_cpp,uvicorn,fastapi,pydantic_settings,sse_starlette,starlette_context,diskcache,jinja2,numpy' 2>/dev/null \
                || uv pip install --python .gpu-venv/bin/python uvicorn fastapi pydantic-settings sse-starlette starlette-context diskcache jinja2 numpy
        fi
        run .gpu-venv/bin/python -m llama_cpp.server --model "$GGUF" \
            --n_gpu_layers -1 --n_ctx 16384 --host 127.0.0.1 --port "$PORT"
        exit 0
    fi
fi

# 兜底路线 C 构建 llama-server：无 wheel / 显式 C_BUILD=1 / 本地 gguf 缺失
if [ "$PRINT" -eq 0 ] && ! command -v llama-server >/dev/null 2>&1; then
    echo "llama.cpp 未安装。见 README「安装推理服务」；GPU_PY 路线需 silicon-memory CUDA wheel + 本地 gguf。" >&2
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
