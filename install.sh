#!/usr/bin/env bash
# clone 后一键安装：装 MCP 命令 + 注册 skill + 提示 MCP 配置
set -euo pipefail
cd "$(dirname "$0")"

uv tool install --force .
mkdir -p "$HOME/.config/opencode/skills"
ln -sfn "$PWD/skills/apply-edit" "$HOME/.config/opencode/skills/apply-edit"

echo "✓ apply-edit-mcp 命令已安装"
echo "✓ skill 已链接到 ~/.config/opencode/skills/apply-edit"
echo
echo "剩余两步："
echo "1. 把 examples/mcp.json 里的 mcp 段合并进 opencode.json（合并，勿覆盖现有配置）"
echo "2. 安装 llama.cpp 后运行 ./serve.sh 启动推理服务"
