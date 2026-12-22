"""9.0.1 行为基线。只预设模型的 HTTP 响应，检查实际发出的请求和数据库状态。"""

import json
from datetime import date

import pytest
from app.db.tasks import TaskDraft

from . import BODY, LECTURE

SEARCH = "search_szu_notices"


def call(key, name, **args):
    return {
        "id": key,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def results(request):
    return {
        m["tool_call_id"]: json.loads(m["content"])
        for m in request["messages"]
        if m["role"] == "tool"
    }


class TestAgentBaseline:
    def test_plain_followup(self, chat):
        chat("讲讲梯度", {"content": "梯度指向函数上升最快的方向。"})
        _, requests = chat("能再通俗点吗？", {"content": "想象一下上山。"})
        assert len(requests) == 1
        assert [m["content"] for m in requests[0]["messages"][-3:]] == [
            "讲讲梯度",
            "梯度指向函数上升最快的方向。",
            "能再通俗点吗？",
        ]

    def test_task_followup_reloads_only_shown_objects(self, chat, memory, confirm):
        task = memory.board.save(TaskDraft(title="开组会", due=str(date.today())))
        reply, requests = chat("本周有什么任务")
        assert "开组会" in reply and not requests
        memory.board.save(task.data.model_copy(update={"progress": "材料已提交"}), previous=task)
        memory.board.save(TaskDraft(title="后来新增的任务", due=str(date.today())))
        confirm.side_effect = [True]
        _, requests = chat(
            "哪个最紧急？",
            {"tool_calls": [call("review", "list_tasks", mode="shown")]},
            {"content": "开组会"},
        )
        assert len(requests) == 2 and confirm.call_count == 1
        assert "开组会" not in str(requests[0])
        assert "后来新增的任务" not in str(requests)
        (record,) = results(requests[1])["review"]["tasks"]
        assert (record["id"], record["progress"]) == (task.id, "材料已提交")

    def test_two_tools_and_one_consent(self, chat, memory, confirm):
        task = memory.board.save(TaskDraft(title="交报告", progress="写完初稿"))
        confirm.side_effect = [True]
        _, requests = chat(
            "查一下交报告的任务以及它的变更历史",
            {"tool_calls": [call("find", "list_tasks", title="交报告")]},
            {"tool_calls": [call("history", "task_history", task_id=task.id)]},
            {"content": "交报告只有一条记录。"},
        )
        assert len(requests) == 3 and confirm.call_count == 1
        assert list(results(requests[1])) == ["find"]
        last = results(requests[2])
        assert list(last) == ["find", "history"]
        assert last["find"]["tasks"] == last["history"]["tasks"]
        assert last["history"]["tasks"][0]["progress"] == "写完初稿"

    def test_notice_refine(self, chat, notices, memory):
        chat(
            "最近七天有哪些 AI 公文？",
            {"tool_calls": [call("ai", SEARCH, period="近七天", keyword="AI")]},
            {"content": "找到这些公文。"},
        )
        reply, requests = chat(
            "和奖学金相关的呢？",
            {"tool_calls": [call("grant", SEARCH, mode="refine", keyword="奖学金")]},
            {"content": "以下是申请通知。"},
        )
        assert (
            len(requests) == 2
            and LECTURE not in str(requests)
            and "奖学金申请" not in str(requests)
        )
        assert "近七天" in str(requests[0]["messages"])
        assert "奖学金申请" in reply and "往年奖学金" not in reply
        assert memory.focus.items == ("3",)

    @pytest.mark.parametrize(
        "question, filters",
        [
            ("微众冠名讲座，能帮我简单说说这个吗？", {"keyword": "微众冠名讲座"}),
            ("第二条具体讲什么？", {"position": 2}),
        ],
        ids=["title", "position"],
    )
    def test_notice_explanation_uses_body(self, chat, notices, confirm, question, filters):
        """G1 按标题找到唯一公文，或按之前的序号直接读，均可继续解释。"""
        first, _ = chat(
            "最近的 AI 公文",
            {"tool_calls": [call("list", SEARCH, keyword="AI")]},
            {"content": "有两条。"},
        )
        assert first.index("AI 论坛") < first.index(LECTURE)
        unread = notices.unread_count()
        confirm.side_effect = [True]
        steps = []
        if "keyword" in filters:
            steps.append({"tool_calls": [call("find", SEARCH, **filters)]})
            filters = {}
        steps.append({"tool_calls": [call("detail", "get_notice_detail", **filters)]})
        reply, requests = chat(question, *steps, {"content": "这场讲座讨论远程办公时的工作压力。"})
        assert "工作压力" in reply and "AI 论坛" not in reply and "view.asp?id=1" in reply
        assert len(requests) == len(steps) + 1 and BODY not in str(requests[:-1])
        assert results(requests[-1])["detail"]["body"] == BODY
        assert confirm.call_count == 1 and BODY in confirm.call_args.args[0]
        assert notices.unread_count() == unread

    def test_authorized_list_can_continue_to_body(self, chat, notices, confirm):
        """G2 共享列表只授权列表，接着用正文工具需独立授权。"""
        confirm.side_effect = [True, True]
        _, requests = chat(
            "帮我分析微众冠名讲座",
            {"tool_calls": [call("list", SEARCH, keyword="微众", analyze=True)]},
            {"tool_calls": [call("read", "get_notice_detail")]},
            {"content": "讨论远程办公。"},
        )
        assert len(requests) == 3 and confirm.call_count == 2
        assert LECTURE in results(requests[1])["list"]["items"]
        assert requests[1]["tools"] and BODY not in str(requests[1])
        assert BODY not in str(confirm.call_args_list[0])
        assert results(requests[-1])["read"]["body"] == BODY
        _, followup = chat("聊点别的", {"content": "好。"})
        assert LECTURE not in str(followup) and BODY not in str(followup)

    def test_reject_stops_batch_and_does_not_replay(self, chat, notices, confirm, memory):
        confirm.side_effect = [False]
        question = "分析微众讲座，再添加任务准备材料"
        reply, requests = chat(
            question,
            {
                "tool_calls": [
                    call("private", SEARCH, keyword="微众", analyze=True),
                    call("write", "save_task", title="准备材料"),
                ]
            },
        )
        assert "取消共享" in reply and len(requests) == 1
        assert confirm.call_count == 1 and not memory.board.tasks()
        assert memory.focus is None
        _, followup = chat("继续", {"content": "需要重新查询。"})
        assert LECTURE not in str(requests + followup) and BODY not in str(requests + followup)

    @pytest.mark.parametrize("approve", [False, True], ids=["cancel", "commit"])
    def test_write_receipt_matches_database(self, chat, memory, confirm, approve):
        confirm.side_effect = [approve]
        question = "帮我添加任务准备汇报"
        reply, requests = chat(
            question,
            {"tool_calls": [call("save", "save_task", title="准备汇报")]},
        )
        assert len(requests) == 1 and confirm.call_count == 1
        tasks = memory.board.tasks()
        if approve:
            assert [t.data.title for t in tasks] == ["准备汇报"]
            assert f"本机已添加任务 #{tasks[0].id}" in reply
        else:
            assert not tasks and "已取消任务变更" in reply
