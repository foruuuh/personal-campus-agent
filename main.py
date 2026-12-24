import argparse
import logging
import sys
from datetime import date

from app.agent import CampusAgent
from app.conversation import create_agent, request_memory
from app.core.budget import ContextOverflow
from app.db.database import open_database
from app.db.history import MAIN
from app.memory import MemoryManager
from app.profile_commands import local_command
from app.task_tools import quick_list
from app.tool_calling import AgentLoopError
from openai import APIConnectionError, APIStatusError, OpenAIError
from sqlalchemy.exc import SQLAlchemyError


def main():
    parser = argparse.ArgumentParser(description="个人校园助手")
    parser.add_argument(
        "--trace", action="store_true", help="显示模型请求轮次、工具名及已允许展示的参数和结果"
    )
    parser.add_argument(
        "--local", action="store_true", help="只使用本地资料、偏好和学习计算，无需模型密钥"
    )
    parser.add_argument(
        "--no-recall", action="store_true", help="关闭自动检索，保留模型主动调用记忆工具的能力"
    )
    parser.add_argument("--confirm-reads", action="store_true", help="恢复逐次确认读取的模式")
    parser.add_argument(
        "--no-extract", action="store_true", help="关闭自动提取，保留明确要求的保存操作"
    )
    args = parser.parse_args()
    if args.trace:
        logging.basicConfig(format="%(message)s", stream=sys.stdout)
        logging.getLogger("campus.trace").setLevel(logging.INFO)

    with open_database() as sessions:
        # 本地账户由程序指定。整个会话共享记忆，每次提问重新创建工具和授权状态。
        memory = MemoryManager(
            sessions, user_id=1, scope=MAIN, personal_mode=not args.confirm_reads
        )
        agent = None
        if not args.local:
            agent = create_agent(
                memory,
                confirm=confirm,
                notify=print,
                auto_recall=not args.no_recall,
                auto_extract=not args.no_extract,
                extract=request_memory,
            )
        chat_loop(agent, memory, auto_extract=not args.no_extract)


def confirm(message: str) -> bool:
    try:
        return input(f"{message}。输入“确认”继续，其他输入取消：").strip() == "确认"
    except (EOFError, KeyboardInterrupt):
        return False


def chat_loop(agent: CampusAgent | None, memory: MemoryManager, *, auto_extract: bool = True):
    print("========== Personal Campus Agent ==========")
    if agent is None:
        print("本地模式 · 不调用模型")
    else:
        print("Enter   发送消息")
        print(
            "聊天及相关待办、公文和个人记忆会按需发送给模型。跨会话查看原话和修改待办前会确认。"
            if memory.personal_mode
            else "聊天和可用上下文会发送给模型。读取本机资料前会询问。"
        )
        if auto_extract:
            print("自动提取可能单独发送本轮原话，格式有误时可再请求一次。加 --no-extract 关闭。")
        else:
            print("自动提取已关闭，仍可明确要求保存。")
        print("/clear  清空短期对话，保留本地资料")
    print("/portrait  查看动态画像")
    print("/notices   查询本地公文通")
    print("/tasks  查看已确认的任务和进展")
    print("/help   本地命令、个人资料和学习偏好")
    print("/exit   退出程序")

    while True:
        try:
            question = input("\n你：").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见！")
            break

        if question == "/exit":
            print("再见！")
            break

        if question == "/clear" and agent is not None:
            agent.clear_memory()
            print("短期记忆已清空")
            continue

        if not question:
            continue

        if agent is None and memory.board and (period := quick_list(question)):
            question = "/tasks " + period
        if question.startswith("/"):
            try:
                result = local_command(memory, question, today=date.today(), confirm=confirm)
            except ValueError as exc:
                print(f"输入有误，{exc}")
            except SQLAlchemyError:
                print("本地数据库操作失败，未提交本次修改。")
            else:
                print(result)
            continue

        if agent is None:
            print("本地模式仅接受命令。输入 /help 查看用法。")
            continue

        try:
            answer = agent.chat(question)

        except (AgentLoopError, ContextOverflow) as e:
            print(f"本轮已停止，{e}")
            continue
        except SQLAlchemyError:
            print("本地记忆操作失败，请用 /profile 或 /prefs 核对已保存的设置。")
            continue
        except APIConnectionError:
            print("多次连接模型失败或超时，请稍后再试。已确认保存成功的资料仍然有效。")
            continue
        except APIStatusError as e:
            print(f"模型服务请求失败（HTTP {e.status_code}）。本地保存结果请以终端回执为准。")
            continue
        except (OpenAIError, ValueError) as e:
            print(f"本轮请求失败：{type(e).__name__}")
            continue

        print(f"\n校园助手：{answer}")
        covered = memory.context.digest.covered
        print(
            f"\n当前记忆轮数：{agent.turn_count}" + (f" · 已压缩 {covered} 轮" if covered else "")
        )


if __name__ == "__main__":
    main()
