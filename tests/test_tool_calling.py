import json

from app.tool_calling import run_with_tools


def test_study_call():

    def fake_request(messages, tool_choice):

        if tool_choice == "auto":
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "study_time",
                            "arguments": json.dumps({
                                "sessions": 3,
                                "focus_minutes": 45,
                                "break_minutes": 10
                            })
                        }
                    }
                ]
            }

        assert tool_choice == "none"

        assert messages[-2]["tool_calls"][0]["id"] == "call_1"

        result = messages[-1]

        assert result["role"] == "tool"
        assert result["tool_call_id"] == "call_1"

        assert json.loads(result["content"]) == {
            "study": 135,
            "rest": 20,
            "total": 155
        }

        return {
            "role": "assistant",
            "content": "共 155 分钟"
        }

    messages = [
        {
            "role": "user",
            "content": "学习3段，每段45分钟，段间休息10分钟"
        }
    ]

    answer = run_with_tools(messages, fake_request)

    assert answer == "共 155 分钟"