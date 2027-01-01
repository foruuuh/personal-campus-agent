"""终端与桌面共享同一服务。终端使用文本确认，不保留聊天原文。"""

import argparse
import sys

from app.services import Kind, StorageError, open_service
from app.services.contracts import MAIN
from app.services.diagnostics import trace_line


def main():
    parser = argparse.ArgumentParser(description="个人校园助手")
    parser.add_argument("--trace", action="store_true", help="显示模型请求、工具和确认状态")
    parser.add_argument(
        "--local",
        action="store_true",
        help="使用本地命令查图书馆指南、待办和公文，也能管理资料与偏好，无需模型密钥",
    )
    parser.add_argument(
        "--no-recall", action="store_true", help="关闭自动检索，保留模型主动调用记忆工具的能力"
    )
    parser.add_argument("--confirm-reads", action="store_true", help="恢复逐次确认读取的模式")
    parser.add_argument(
        "--no-extract", action="store_true", help="关闭自动提取，保留明确要求的保存操作"
    )
    parser.add_argument(
        "--stream", action="store_true", help="逐段显示回复，若草稿被撤回会另行提示"
    )
    args = parser.parse_args()
    if sys.platform == "win32":
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    try:
        with open_service() as service:
            session = service.session(MAIN, personal_mode=not args.confirm_reads)
            chat_loop(session, args)
    except (StorageError, OSError):
        print("无法打开本机数据，请检查数据库路径及文件权限。", file=sys.stderr)
        return 1
    return 0


def confirm(message: str) -> bool:
    try:
        return input(f"{message}。输入“确认”继续，其他输入取消：").strip() == "确认"
    except (EOFError, KeyboardInterrupt):
        return False


def chat_loop(session, args):
    auto_extract = not args.no_extract
    print("========== Personal Campus Agent ==========")
    if args.local:
        print("本地模式 · 不调用模型")
    else:
        print("Enter   发送消息")
        print(
            "聊天及相关待办、公文和个人记忆会按需发送给模型。跨会话查看原话和修改待办前会确认。"
            if not args.confirm_reads
            else "聊天和可用上下文会发送给模型。读取本机资料前会询问。"
        )
        if auto_extract:
            print("回复后会单独发送本轮问答和同会话最近两轮摘录以学习记忆。加 --no-extract 关闭。")
            print("/review  审核后台记忆建议，未处理的建议退出时清空")
        else:
            print("自动提取已关闭，仍可明确要求保存。")
        print("/clear  清空短期对话，保留本地资料")
    print("/portrait  查看动态画像")
    print("/knowledge 查询本地图书馆指南")
    print("/notices   查询本地公文通")
    print("/tasks  查看已确认的任务和进展")
    print("/help   本地命令、个人资料和学习偏好")
    print("/exit   退出程序")

    def show_receipts():
        # 终端不归档对话，输入期间不抢占提示符，在下一次交互时显示已提交的结果。
        if auto_extract and not args.local:
            for receipt in session.background.take_receipts(None):
                print(f"[后台记忆] {receipt.text}")

    while True:
        show_receipts()
        try:
            question = input("\n你：").strip()
            show_receipts()
        except (EOFError, KeyboardInterrupt):
            print("\n再见！")
            break

        if question == "/exit":
            print("再见！")
            break

        if question == "/clear" and not args.local:
            session.background.cancel()
            session.clear_short_term()
            print("短期记忆已清空")
            continue

        if not question:
            continue

        if question == "/review" and session.background:
            try:
                items = session.background.suggestions()
                if not items:
                    print("暂无待审核建议。")
                for item in items:
                    print(item.preview)
                    try:
                        choice = input("输入“确认”保存，“忽略”丢弃，回车稍后处理：").strip()
                    except (KeyboardInterrupt, EOFError):
                        break
                    if choice in ("确认", "忽略"):
                        applied = session.background.decide(item, choice == "确认")
                        print(
                            ("已保存。" if choice == "确认" else "已忽略。")
                            if applied
                            else "记录已变化，建议失效。"
                        )
            except (ValueError, StorageError):
                print("未能完成审核，请在本机核对。")
            continue

        try:
            job = session.turn(
                question,
                local=args.local,
                recall=not args.no_recall,
                extract=auto_extract,
                stream=args.stream,
                archive=False,
                task_cards=False,
                live_services=False,
                # 终端只在普通问答注册已启用的外部工具，不开启校园在线服务。
                allow_mcp=not args.local,
            )
        except ValueError as exc:
            print(str(exc))
            continue

        preview = ""

        def consume(event):
            nonlocal preview
            if args.trace and (line := trace_line(event)):
                print(line)
            if event.kind == Kind.CONFIRM:
                job.respond(event.request_id, confirm(event.text))
            elif event.kind == Kind.NOTICE:
                print(event.text)
            elif event.kind == Kind.DELTA:
                if not preview:
                    print("\n校园助手：", end="")
                print(event.text, end="", flush=True)
                preview += event.text
            elif event.kind == Kind.RESET and preview:
                print("\n[已撤回上方草稿]")
                preview = ""

        result = job.run(consume)
        if preview:
            print()
        if result.local or result.failed:
            print(result.answer)
            continue
        if preview.strip() and result.answer.startswith(preview.strip() + "\n\n"):
            # 已流式显示通过核对的正文，后续只输出本机附加的来源或回执。
            print(result.answer[len(preview.strip()) :].lstrip("\n"))
        elif preview.strip() != result.answer.strip():
            print(f"\n校园助手：{result.answer}")
        covered = session.covered
        print(
            f"\n当前记忆轮数：{session.turn_count}" + (f" · 已压缩 {covered} 轮" if covered else "")
        )


if __name__ == "__main__":
    sys.exit(main())
