"""本地规则、授权边界及真实 Agent Loop 的离线回归测试。"""

import json
import logging
from datetime import date, time, timedelta

import pytest
from app.agent import CampusAgent
from app.db.database import open_database
from app.memory import MemoryManager
from app.memory.recall import MemoryStatus, RecallPlan, plan_recall
from app.memory.tools import MemoryTurn
from app.tool_calling import AgentLoopError, run_with_tools
from sqlalchemy.exc import SQLAlchemyError

TODAY = date(2026, 12, 15)
TOMORROW = TODAY + timedelta(days=1)
DURATIONS = ("focus_minutes", "break_minutes")


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "test.db") as sessions:
        manager = MemoryManager(sessions, user_id=7)
        manager.update_profile(
            name="小北", university="示例大学", major="数学", research_direction="图论"
        )
        manager.set_preferences(study_end=time(21), focus_minutes=45, break_minutes=10)
        manager.set_preferences(only_on=TODAY, study_end=time(22), break_minutes=0)
        yield manager


def messages(question):
    return [{"role": "system", "content": "系统规则"}, {"role": "user", "content": question}]


def turn(memory, confirm):
    return MemoryTurn(memory, today=TODAY, confirm=confirm, notify=lambda _: None)


def payload(context):
    return json.loads(context[-1]["content"].splitlines()[1])


@pytest.mark.parametrize(
    "question",
    [
        "你好",
        "我的信息安全课怎么复习？",
        "介绍一下计算机视觉",
        "帮我写一篇关于大学生学习习惯的论文",
        "我室友每天最晚学到几点？",
        "我刚才说我的专业是什么？",
        "我叫小北，研究方向是图论",
        "请记住我平时每段专注45分钟",
        "我的研究方向是图像分割",
        "把我的学习偏好改成专注50分钟",
        "如果我是硕士研究生，会有哪些课程？",
        "今天和明天我最晚学到几点？",
        "2026-02-30我最晚学到几点？",
        "我学习三轮，每轮专注45分钟，休息10分钟需要多久？",
    ],
)
def test_no_match_does_not_access_database(question):
    original = messages(question)
    # 没有连接数据库，任何提前读取都会报错。
    assert turn(MemoryManager(), pytest.fail).prepare_messages(original) == original


@pytest.mark.parametrize(
    "question,expected",
    [
        ("我叫什么名字？", RecallPlan(profile=("name",))),
        ("我在哪所大学，学的什么专业？", RecallPlan(profile=("university", "major"))),
        ("我是研几？", RecallPlan(profile=("education_level", "grade"))),
        ("结合我的研究方向推荐论文", RecallPlan(profile=("research_direction",))),
        ("按我的习惯学三段要多久？", RecallPlan(preferences=DURATIONS, day=TODAY)),
        ("按我平时的习惯学三轮要多久？", RecallPlan(preferences=DURATIONS)),
        ("我明晚最晚可以学习到几点？", RecallPlan(preferences=("study_end",), day=TOMORROW)),
        ("2026-12-16我可以学到几点？", RecallPlan(preferences=("study_end",), day=TOMORROW)),
        ("按我的习惯学三段，每段专注35分钟", RecallPlan(preferences=("break_minutes",), day=TODAY)),
        (
            "按我的习惯帮我安排今天的学习计划",
            RecallPlan(preferences=(*DURATIONS, "study_end"), day=TODAY),
        ),
    ],
)
def test_select_fields_and_scope(question, expected):
    assert plan_recall(question, TODAY) == expected


def test_automatic_recall_then_calculation(memory, caplog, monkeypatch):
    """第一次模型请求已有获得授权的偏好，模型直接回答。"""
    caplog.set_level(logging.INFO, logger="campus.trace")
    question = "按我的习惯学三段要多久？"
    prompts, requests, reads = [], [], []
    get_preferences = memory.get_preferences

    def read(day):
        reads.append(day)
        return get_preferences(day)

    def request(context, tool_choice):
        requests.append(context)
        assert tool_choice == "auto"
        assert payload(context) == {
            "preferences": {"focus_minutes": 45, "break_minutes": 0},
            "scope": str(TODAY),
        }
        return {"content": "共 135 分钟"}

    def generate(original):
        current = turn(memory, lambda text: prompts.append(text) or True)
        context = current.prepare_messages(original)
        assert original[-1]["content"] == question
        return run_with_tools(context, request, tools=current.tools)

    monkeypatch.setattr(memory, "get_preferences", read)
    assert CampusAgent(generate=generate, memory=memory).chat(question) == "共 135 分钟"
    assert len(prompts) == 1 and "22:00" not in prompts[0]
    assert len(requests) == 1 and reads == [TODAY]
    assert memory.get_messages() == [
        {"role": "user", "content": question},
        {"role": "assistant", "content": "共 135 分钟"},
    ]
    assert "[Memory] 自动检索命中 2 项" in caplog.text
    assert "[Tool Call]" not in caplog.text
    assert "[Arguments]" not in caplog.text and "[Tool Result]" not in caplog.text
    assert "小北" not in str(requests) and "22:00" not in str(requests)


def test_mixed_recall_once_and_request_only_additional_fields(memory, monkeypatch):
    prompts = []
    current = turn(memory, lambda text: prompts.append(text) or True)
    context = current.prepare_messages(messages("结合我的专业和学习习惯，帮我安排明天的学习计划"))
    assert payload(context) == {
        "profile": {"major": "数学"},
        "preferences": {"focus_minutes": 45, "break_minutes": 10, "study_end": "21:00"},
        "scope": str(TOMORROW),
    }
    assert len(prompts) == 1 and "数学" in prompts[0] and "图论" not in prompts[0]
    with monkeypatch.context() as patch:
        patch.setattr(memory, "get_profile", pytest.fail)
        patch.setattr(memory, "get_preferences", pytest.fail)
        assert json.loads(
            current.tools.execute("get_user_profile", '{"fields":["major"]}').content
        ) == {
            "status": "ok",
            "major": "数学",
        }
        result = current.tools.execute(
            "get_study_preferences", '{"scope":"明天","fields":["study_end"]}'
        ).content
        assert json.loads(result) == {"status": "ok", "study_end": "21:00"}
        assert len(prompts) == 1

    current.tools.execute("get_user_profile", '{"fields":["major","research_direction"]}')
    assert len(prompts) == 2 and "图论" in prompts[1] and "数学" not in prompts[1]
    current.tools.execute("get_study_preferences", '{"scope":"今天","fields":["study_end"]}')
    assert len(prompts) == 3 and "22:00" in prompts[2]


@pytest.mark.parametrize(
    "question, expected_prompts",
    [("我叫什么名字？", 1), ("不要使用我的记忆，猜猜我叫什么名字？", 0)],
)
def test_denial_protects_against_later_tool_calls_and_history(memory, question, expected_prompts):
    prompts = []
    current = turn(memory, lambda text: prompts.append(text) or False)
    old = messages(question)
    old[1:1] = [
        {"role": "user", "content": "我叫小北"},
        {"role": "assistant", "content": "你好小北"},
    ]
    actual = current.prepare_messages(old)
    assert "小北" not in str(actual) and actual[-1]["content"] == question
    for name, args in [
        ("get_user_profile", {"fields": ["name"]}),
        ("get_study_preferences", {"scope": "今天", "fields": ["break_minutes"]}),
        ("propose_profile_update", {"name": "覆盖"}),
    ]:
        assert json.loads(current.tools.execute(name, json.dumps(args)).content) == {
            "status": "cancelled"
        }
    assert len(prompts) == expected_prompts
    assert memory.get_profile().name == "小北"
    assert "小北" in str(turn(memory, lambda _: True).prepare_messages(messages("我叫什么名字？")))


def test_unknown_fields_and_new_turn_use_fresh_database_values(memory):
    question = messages("我在哪个学院？")
    assert payload(turn(memory, pytest.fail).prepare_messages(question)) == {
        "profile": {"college": None}
    }
    memory.update_profile(college="理学院")
    assert payload(turn(memory, lambda _: True).prepare_messages(question)) == {
        "profile": {"college": "理学院"}
    }


def test_edit_invalidates_approved_values(memory):
    current = turn(memory, lambda _: True)
    current.prepare_messages(messages("先查看原来的专业，再把我的专业改成物理。"))
    original = current.tools.execute("get_user_profile", '{"fields":["major"]}').content
    assert json.loads(original) == {"status": "ok", "major": "数学"}
    current.tools.execute("propose_profile_update", '{"major":"物理"}')
    result = current.tools.execute("get_user_profile", '{"fields":["major"]}').content
    assert json.loads(result) == {"status": "ok", "major": "物理"}


def test_profile_answer_uses_authorized_student_identity(memory):
    current = turn(memory, lambda _: True)
    question = (
        "你还记得我叫什么名字、在哪所大学、是什么专业、读研几、研究方向是什么吗？请用一句话回答。"
    )
    context = current.prepare_messages(messages(question))
    assert current.status is MemoryStatus.FOUND
    assert "当前用户本人" in context[-1]["content"]
    assert current.tools.schemas() == []
    assert current.finalize_reply("我叫小北，就读于示例大学。") == "你叫小北，就读于示例大学。"
    assert current.finalize_reply("我叫**小北**。") == "你叫**小北**。"
    for answer in ["我可以帮你查看。", "你叫小北。", "你说过“我叫小北”。", "我是小北的校园助手。"]:
        assert current.finalize_reply(answer) == answer


def test_first_person_draft_is_not_rewritten(memory):
    current = turn(memory, lambda _: True)
    current.prepare_messages(messages("根据我的名字和专业帮我写一段第一人称自我介绍"))
    assert current.tools.has_available_tools
    assert current.finalize_reply("我叫小北，我学数学。") == "我叫小北，我学数学。"


@pytest.mark.parametrize("empty", [True, False], ids=["T16-empty", "T13-denied"])
def test_direct_profile_query_needs_no_tools(empty, tmp_path):
    with open_database(tmp_path / "profile.db") as sessions:
        memory = MemoryManager(sessions)
        if not empty:
            memory.update_profile(name="小北")
        prompts, requests = [], []
        current = turn(memory, lambda text: prompts.append(text) or False)
        question = "我是什么专业的？" if empty else "我叫什么名字？"
        context = current.prepare_messages(messages(question))
        assert current.tools.schemas() == []

        def respond(context, tool_choice):
            requests.append(tool_choice)
            assert payload(context) == {"profile": {"major": None}}
            return {"content": "专业尚未设置。"}

        answer = run_with_tools(context, respond, tools=current.tools)
        if empty:
            assert current.status is MemoryStatus.NOT_SET
            assert requests == ["none"] and answer == "专业尚未设置。"
        else:
            assert current.status is MemoryStatus.DECLINED
            assert requests == []
            assert answer == "你这次没有授权我查看姓名，所以我无法确认你叫什么。"
            assert "小北" not in str(context)
        assert len(prompts) == (0 if empty else 1)
        # 本轮收窄工具列表不影响下一轮和关闭自动检索时的工具回退。
        next_turn = turn(memory, pytest.fail)
        next_turn.prepare_messages(messages(question), auto_recall=False)
        assert "get_user_profile" in [s["function"]["name"] for s in next_turn.tools.schemas()]
        assert next_turn.status is None


@pytest.mark.parametrize(
    "question", ["你还记得我的名字吗？", "我是什么专业的？", "我叫什么名字、在哪所大学？"]
)
def test_denied_lookup_does_not_depend_on_private_values(memory, question):
    current = turn(memory, lambda _: False)
    context = current.prepare_messages(messages(question))
    answer = run_with_tools(context, pytest.fail, tools=current.tools)
    assert "没有授权" in answer and "无法确认" in answer
    assert all(word not in answer for word in ("小北", "数学", "示例大学", "未设置", "未保存"))


def test_lookup_status_is_for_the_requested_fields(memory):
    current = turn(memory, lambda _: True)
    current.prepare_messages(messages("我的专业和学院是什么？"))
    assert current.status is MemoryStatus.FOUND
    result = current.tools.execute("get_user_profile", '{"fields":["college"]}').content
    assert json.loads(result) == {"status": "not_set"}
    assert current.status is MemoryStatus.NOT_SET
    result = current.tools.execute(
        "get_study_preferences", '{"scope":"今天","fields":["break_minutes"]}'
    ).content
    assert json.loads(result) == {"status": "ok", "break_minutes": 0}
    assert current.status is MemoryStatus.FOUND


def test_read_error_stops_before_sharing_partial_results(memory, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="campus.trace")

    def fail_read(day):
        raise SQLAlchemyError("数据库异常细节")

    monkeypatch.setattr(memory, "get_preferences", fail_read)
    current = turn(memory, pytest.fail)
    with pytest.raises(AgentLoopError, match="暂时无法读取本地记忆") as error:
        current.prepare_messages(messages("结合我的专业和学习习惯，帮我安排明天的学习计划"))
    assert current.status is MemoryStatus.ERROR
    assert current.tools.schemas() == []
    assert "数学" not in caplog.text and "数据库异常细节" not in caplog.text + str(error.value)


def test_denial_hides_all_tools_for_this_turn(memory):
    current = turn(memory, lambda _: False)
    current.prepare_messages(messages("按我的习惯学三段要多久？"))
    assert current.tools.schemas() == []


@pytest.mark.parametrize("automatic", [True, False])
def test_explicit_opt_out_for_identity_skips_database_and_model(automatic):
    current = turn(MemoryManager(), pytest.fail)  # 没有数据库连接
    context = current.prepare_messages(
        messages("不要使用我的记忆，猜猜我叫什么名字？"), auto_recall=automatic
    )
    assert current.status is MemoryStatus.DECLINED
    assert "没有授权我查看姓名" in run_with_tools(context, pytest.fail, tools=current.tools)


def test_explicit_opt_out_still_allows_an_unrelated_question():
    current = turn(MemoryManager(), pytest.fail)
    original = messages("不要使用个人资料，请解释 Python 装饰器。")
    context = current.prepare_messages(original)
    assert current.status is MemoryStatus.DECLINED
    assert current.tools.local_reply is None
    assert context[-1] == original[-1]
    assert current.tools.schemas() == []


def test_dates_have_separate_values_in_one_read_preview(memory):
    prompts = []
    current = turn(memory, lambda message: prompts.append(message) or True)
    original = messages("今天和明天我最晚学到几点？")
    context = current.prepare_messages(original)

    def request(context, tool_choice):
        if context[-1]["role"] == "user":
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": scope,
                        "type": "function",
                        "function": {
                            "name": "get_study_preferences",
                            "arguments": json.dumps({"scope": scope, "fields": ["study_end"]}),
                        },
                    }
                    for scope in ("今天", "明天")
                ],
            }
        assert {m["tool_call_id"]: json.loads(m["content"])["study_end"] for m in context[-2:]} == {
            "今天": "22:00",
            "明天": "21:00",
        }
        return {"content": "今天 22:00，明天 21:00。"}

    run_with_tools(context, request, tools=current.tools)
    (preview,) = prompts
    today, tomorrow = preview.split("；")
    assert "2026-12-15" in today and "22:00" in today
    assert "2026-12-16" in tomorrow and "21:00" in tomorrow


def test_declining_combined_preview_withholds_both_days(memory):
    prompts = []
    current = turn(memory, lambda prompt: prompts.append(prompt) or False)
    current.prepare_messages(messages("今天和明天我最晚学到几点？"))
    current.tools.preview_batch(
        [
            ("get_study_preferences", json.dumps({"scope": scope, "fields": ["study_end"]}))
            for scope in ("今天", "明天")
        ]
    )
    for scope in ("今天", "明天"):
        data = current.tools.execute(
            "get_study_preferences", json.dumps({"scope": scope, "fields": ["study_end"]})
        )
        assert "22:00" not in data.content and "21:00" not in data.content
    assert len(prompts) == 1 and current.status is MemoryStatus.DECLINED


def test_tool_cache_does_not_replay_a_value_after_edit_or_refusal(memory):
    approvals = iter([True, True, True, False])
    current = turn(memory, lambda _: next(approvals))
    calls = [
        ("get_user_profile", {"fields": ["major"]}),
        ("propose_profile_update", {"major": "物理"}),
        ("get_user_profile", {"fields": ["major"]}),
        ("get_user_profile", {"fields": ["name"]}),
        ("get_user_profile", {"fields": ["major"]}),
    ]

    def request(context, tool_choice):
        if not context or context[-1]["tool_call_id"] == "2":
            start, end = (0, 3) if not context else (3, 5)
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": str(i),
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for i, (name, args) in enumerate(calls[start:end], start)
                ],
            }
        assert [json.loads(m["content"]) for m in context if m["role"] == "tool"] == [
            {"status": "ok", "major": "数学"},
            {"status": "saved"},
            {"status": "ok", "major": "物理"},
            {"status": "cancelled"},
            {"status": "cancelled"},
        ]
        assert current.tools.schemas() == []
        return {"content": "已取消。"}

    assert run_with_tools([], request, tools=current.tools) == "已取消。"
