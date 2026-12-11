# 坑位：mcp 2.x FastMCP 更名导致 import 崩溃（2026-12-11）

## 现象
`from mcp.server.fastmcp import FastMCP` 在 mcp 2.x 下抛
`ModuleNotFoundError: No module named 'mcp.server.fastmcp'`（pip 默认装最新 2.x）。

## 根因
mcp 2.x 把 FastMCP 更名为 MCPServer（`from mcp.server.mcpserver import MCPServer`），
并伴随其他 API 变更；官方迁移指南 https://py.sdk.modelcontextprotocol.io/v2/migration/

## 处置（本仓）
pyproject 锁 `"mcp>=1.0,<2"`（v1 API 保持可用），升级 2.x 需按迁移指南改 server.py。

## 教训
MCP server 类项目依赖声明必须带上限：该 SDK 处于快速 breaking 期，
裸 `mcp>=1.0` 会在新环境装机时直接拿到不兼容大版本。
证据：本仓 tests 首轮 collection error → 锁版后测试转绿。
