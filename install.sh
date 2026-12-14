#!/usr/bin/env bash
# clone 后一键安装：装 MCP 命令 + 注册 skill + 提示 MCP 配置
set -euo pipefail
cd "$(dirname "$0")"

UV_NO_CACHE=1 uv tool install --force .
mkdir -p "$HOME/.config/opencode/skills"
target="$HOME/.config/opencode/skills/apply-edit"
if [ -e "$target" ] && [ ! -L "$target" ]; then
    echo "目标已存在且非软链，为避免覆盖请先自行备份移除：$target" >&2
    exit 1
fi
ln -sfn "$PWD/skills/apply-edit" "$target"

ptarget="$HOME/.config/opencode/plugins/apply-edit-router.ts"
mkdir -p "$HOME/.config/opencode/plugins"
if [ -e "$ptarget" ] && [ ! -L "$ptarget" ]; then
    echo "插件目标已存在且非软链，请先自行备份移除：$ptarget" >&2
    exit 1
fi
ln -sfn "$PWD/plugins/apply-edit-router.ts" "$ptarget"
echo "✓ 硬路由插件已链接（重启 opencode service 后生效）"

echo "✓ apply-edit-mcp 命令已安装"
echo "✓ skill 已链接到 ~/.config/opencode/skills/apply-edit"
echo
echo "剩余两步："
echo "1. 把 examples/mcp.json 里的 mcp 段合并进 opencode.json（合并，勿覆盖现有配置）"
echo "2. 运行 ./serve.sh 启动推理服务（默认 GPU_PY 共享模式，自动解析 CUDA wheel 源：共享源/GPU_WHEEL 自装；无源时回落 C 构建 llama-server，见 README）"
