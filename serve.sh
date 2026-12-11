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

exec llama-server -hf "osmosis-ai/Osmosis-Apply-1.7B:${QUANT}" \
    --port "$PORT" -ngl -1
