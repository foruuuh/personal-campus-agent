"""检查 mcp.json 并列出各服务的工具，用来挑选白名单。只连接，不调用任何工具。"""

import sys

from app.mcp.config import CONFIG_PATH
from app.mcp.service import CONNECT_SECONDS, MCPService


def main() -> int:
    if not CONFIG_PATH.exists():
        print(f"没有 {CONFIG_PATH.name}，外部工具处于关闭状态。可复制 mcp.example.json 开始配置。")
        return 0
    service = MCPService()
    for name, reason in service.problems.items():
        print(f"✗ {name} 配置有误：{reason}")
    if not service.active:
        print('没有启用的服务。把要用的服务设为 "enabled": true。')
        return int(bool(service.problems))
    failed = bool(service.problems)
    try:
        service.start()
        for link in service.active:
            link.settled.wait(CONNECT_SECONDS + 5)
            if link.state != "ready":
                print(f"✗ {link.name}：{link.problem or '连接超时'}")
                failed = True
        offered = service.tools()
        for link in service.active:
            if link.state != "ready":
                continue
            chosen = {tool.name: tool for tool in link.tools if tool in offered}
            print(f"✓ {link.name}：提供 {len(link.offered)} 个工具，启用 {len(chosen)} 个")
            for tool in link.offered:
                hints = tool.annotations
                kind = "只读" if hints and hints.read_only_hint else "未声明只读"
                if hints and hints.destructive_hint and not hints.read_only_hint:
                    kind = "会破坏数据"
                if tool.name in chosen:
                    print(f"  [启用] {tool.name} · {kind} · 约 {chosen[tool.name].cost} token")
                else:
                    print(f"  [未用] {tool.name} · {kind}")
            for tool in link.tools:
                if tool not in offered:
                    print(f"  ! 白名单中的 {tool.name} 没有启用：工具声明合计超过上限")
            for name, reason in link.refused.items():
                print(f"  ! 白名单中的 {name} 没有启用：{reason}")
        print(f"\n每次请求约增加 {sum(t.cost for t in offered)} token 的工具声明。")
    finally:
        service.close()
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
