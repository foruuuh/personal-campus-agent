"""接入外部 MCP 服务。默认关闭，由本机的 mcp.json 决定连接谁、放行哪些工具。"""

from app.mcp.service import MCPService
from app.mcp.tools import EXTERNAL_GUIDE, register_mcp_tools

__all__ = ["EXTERNAL_GUIDE", "MCPService", "register_mcp_tools"]
