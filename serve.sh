#!/usr/bin/env bash
# 启动 Osmosis-Apply 推理服务（GPU 全量卸载，OpenAI 兼容接口）
# gated 模型需先 hf auth login 或 export HF_TOKEN=...
set -euo pipefail

PORT="${PORT:-9931}"
QUANT="${QUANT:-F16}"   # 显存紧张时 QUANT=Q4_K_M ./serve.sh

if ! command -v llama-server >/dev/null 2>&1; then
    echo "llama.cpp 未安装。见 README「安装推理服务」。" >&2
    exit 1
fi

if [ -n "${MODEL_PATH:-}" ]; then
    # 本地文件模式：免 HF token（新机器拷贝 gguf 后用此路径）；CPU 构建勿设 GPU_LAYERS
    exec llama-server -m "$MODEL_PATH" --port "$PORT" ${GPU_LAYERS:+-ngl "$GPU_LAYERS"}
fi

# -hf 在线模式：需要 HTTPS 支持的构建 + gated 模型需 HF_TOKEN
exec llama-server -hf "osmosis-ai/Osmosis-Apply-1.7B:${QUANT}" \
    --port "$PORT" -ngl -1
