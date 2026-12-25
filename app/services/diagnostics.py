"""客户端共享的运行记录格式。"""

from app.events import Event, Kind


def trace_line(event: Event):
    """仅显示事件元数据，不从日志反推业务状态。"""
    match event.kind:
        case Kind.THINKING:
            return f"[Agent Loop] 第 {event.text} 次模型请求"
        case Kind.TOOL_STARTED:
            return f"[Tool Call] {event.tool}"
        case Kind.TOOL_FINISHED:
            cache = " · 缓存" if event.cached else ""
            return f"[Tool Result] {event.tool} · {event.status}{cache}"
        case Kind.CONFIRM:
            return "[Confirm] 等待本人确认"
        case Kind.PAYMENT:
            return "[Payment] 请求打开校方支付界面"
        case Kind.RESOLVED:
            return f"[Confirm] {event.status}"
        case Kind.REVIEW:
            if event.status == "booking":
                return "[Review] 场馆操作依据不足，核对本轮工具记录"
            if event.status == "plan":
                return "[Review] 根据本轮查询结果重新选择工具"
            if event.status == "fallback":
                return "[Review] 未通过复核，使用本机结果"
            if event.status:
                return f"[Review] 需要修正 · {event.status}"
            return "[Review] 核对回答依据"
        case Kind.STARTED if event.status == "local":
            return "[Local] 本机处理"
        case Kind.CANCELLED | Kind.FAILED:
            return "已取消" if event.kind == Kind.CANCELLED else "未能完成请求"
    return ""
