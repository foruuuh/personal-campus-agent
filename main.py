from openai import OpenAIError
from app.llm.client import chat
from app.memory.short_term import ShortTermMemory

def read_input() -> str:
    lines = []

    print("\n请输入你的问题，单独输入 /send 发送：")

    while True:
        line = input()

        if not lines and line.strip() in {"/clear", "/exit"}:
            return line.strip()

        if line.strip() == "/send":
            break

        lines.append(line)

    return "\n".join(lines).strip()

def main():
    memory = ShortTermMemory(max_turns=5)

    print("========== Personal Campus Agent ==========")
    print("校园助手已启动")
    print("/send   发送消息")
    print("/clear  清空记忆")
    print("/exit   退出程序")

    while True:
        question = read_input()

        if question == "/exit":
            print("再见！")
            break

        if question == "/clear":
            memory.clear()
            print("短期记忆已清空")
            continue

        if not question:
            print("输入不能为空")
            continue

        try:
            answer = chat(
                user_input=question,
                history=memory.get_messages()
            )

        except (OpenAIError, ValueError) as e:
            print(f"本轮请求失败：{type(e).__name__}")
            continue

        memory.add_turn(question, answer)

        print(f"\n校园助手：{answer}")
        print(f"\n当前记忆轮数：{len(memory)}")



if __name__ == "__main__":
    main()