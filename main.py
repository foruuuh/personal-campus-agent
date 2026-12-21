import argparse
import logging
import sys
from datetime import date

from openai import OpenAIError
from sqlalchemy.exc import SQLAlchemyError

from app.agent import CampusAgent
from app.db.database import open_database
from app.memory.tools import build_chat_tools
from app.profile_commands import LOCAL_USER, local_command
from app.tool_calling import AgentLoopError


def main():
    parser = argparse.ArgumentParser(description="个人校园助手")
    parser.add_argument(
        "--trace", action="store_true", help="显示模型请求轮次、工具名及已允许展示的参数和结果"
    )
    parser.add_argument(
        "--local", action="store_true", help="只使用本地资料、偏好和学习计算，无需模型密钥"
    )
    args = parser.parse_args()
    if args.trace:
        logging.basicConfig(format="%(message)s", stream=sys.stdout)
        logging.getLogger("campus.trace").setLevel(logging.INFO)

    with open_database() as sessions:
        agent = None
        if not args.local:
            from app.llm.client import generate_reply

            def generate(messages):
                tools = build_chat_tools(
                    sessions, user_id=LOCAL_USER, today=date.today(), confirm=confirm, notify=print
                )
                return generate_reply(messages, tools=tools)

            agent = CampusAgent(generate=generate, max_turns=5)
        chat_loop(agent, sessions)


def confirm(message: str) -> bool:
    try:
        return input(f"{message}。输入“确认”继续，其他输入取消：").strip() == "确认"
    except (EOFError, KeyboardInterrupt):
        return False


def chat_loop(agent, sessions):
    print("========== Personal Campus Agent ==========")
    if agent is None:
        print("本地模式 · 不调用模型")
    else:
        print("Enter   发送消息")
        print("聊天内容会发送给模型。读取本地资料给模型或保存偏好前会单独确认。")
        print("/clear  清空短期对话，保留本地资料")
    print("/help   个人资料、学习偏好和时长计算")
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

        if question.startswith("/"):
            try:
                with sessions.begin() as session:
                    result = local_command(session, question, today=date.today(), confirm=confirm)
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

        except AgentLoopError as e:
            print(f"本轮已停止，{e}")
            continue
        except SQLAlchemyError:
            print("本地记忆操作失败，请用 /prefs 核对已保存的设置。")
            continue
        except (OpenAIError, ValueError) as e:
            print(f"本轮请求失败：{type(e).__name__}")
            continue

        print(f"\n校园助手：{answer}")
        print(f"\n当前记忆轮数：{agent.turn_count}")


if __name__ == "__main__":
    main()
