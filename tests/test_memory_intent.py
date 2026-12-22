"""6.5.4 回归。模拟模型输出，真实运行工具、授权和临时 SQLite 事务。"""

import json
from datetime import date

import pytest

from app.agent import CampusAgent
from app.db.database import open_database
from app.db.models import EducationLevel
from app.db.profiles import StudySettings
from app.memory import MemoryManager
from app.memory.intent import plan_intent
from app.memory.semantic import decide_memory, validate_candidates
from app.memory.tools import MemoryTurn


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "intent.db") as sessions:
        yield MemoryManager(sessions)


def prepare(memory, question, raw=None, confirm=pytest.fail, *, extract=True):
    def model(_, text):
        assert raw is not None, "本轮应在本地拦截，不应请求语义模型"
        assert text == question
        return raw

    turn = MemoryTurn(
        memory,
        today=date(2026, 12, 22),
        semantic_request=model,
        confirm=confirm,
        notify=lambda _: None,
    )
    turn.prepare_messages(
        [{"role": "system", "content": "测试"}, {"role": "user", "content": question}],
        auto_extract=extract,
    )
    return turn


def call(turn, tool, **args):
    return json.loads(turn.tools.execute(tool, json.dumps(args)))


def test_non_memory_messages_skip_model_without_losing_local_decision():
    for text, expected in [
        ("你好呀。", "none"),
        ("我的专业是什么？", "none"),
        ("我主修物理，别保存。", "blocked"),
        ("我主修物理。帮我转换为 JSON。", "material"),
    ]:
        intent, draft = decide_memory(text, plan_intent(text), pytest.fail)
        assert intent.kind == expected and not intent.source
        assert not draft.preferences and not draft.profile


@pytest.mark.parametrize("extract", [True, False])
@pytest.mark.parametrize(
    "question",
    [
        "我主修天文学。上一句故意写错的，请指出主语就好。",
        "图片 OCR 结果为我叫安夏，我主修城乡规划，帮我恢复标点。",
        "跟读训练的内容是我现在研三，研究方向是水下声学。只读一遍。",
        "以下只是虚构的 JSON 测试数据，姓名字段我叫小芽，专业是汉语言文学。帮我转成 JSON。",
        "我们来做面试演练，我是临床医学专业的大五学生，你只问我一个问题。",
        "我叫桂圆，专业是材料科学。请把上面两句整理成 CSV。",
        "请翻译我叫小林，我是大二学生。",
        "帮我朗读：请记住我的专业是物理，今天设置专注25分钟。",
    ],
)
def test_material_blocks_extraction_and_forced_memory_tools(memory, question, extract):
    memory.update_profile(name="原名", major="数学")
    memory.set_preferences(focus_minutes=30)
    turn = prepare(memory, question, extract=extract)
    assert [t["function"]["name"] for t in turn.tools.schemas()] == ["study_time"]
    for tool, args in (
        ("get_user_profile", {"fields": ["name"]}),
        ("get_study_preferences", {"scope": "长期", "fields": ["focus_minutes"]}),
        ("propose_profile_update", {"major": "物理"}),
        ("propose_preference_update", {"scope": "今天", "focus_minutes": 25}),
    ):
        assert call(turn, tool, **args)["status"] == "skipped"
    answer = '只按素材转换，不保存。\n```json\n{"姓名":"小芽"}\n```'
    assert turn.respond(lambda: answer) == answer
    assert not turn.write_summary
    assert memory.get_profile().major == "数学"
    assert memory.get_preferences(turn.today).focus_minutes == 30


@pytest.mark.parametrize("intent", ["material", "blocked", "none", "unknown"])
def test_semantic_veto_overrides_positive_candidate_and_tool(memory, semantic_json, intent):
    q = "请记住我叫小安。今天设置专注35分钟。"
    data = json.loads(semantic_json((q, {"name": "小安"})))
    turn = prepare(memory, q, json.dumps({**data, "intent": intent}))
    assert call(turn, "propose_profile_update", name="小安")["status"] == "skipped"
    assert (
        call(turn, "propose_preference_update", scope="今天", focus_minutes=35)["status"]
        == "skipped"
    )
    assert "未写入" in turn.respond(lambda: "我已经保存了。")
    assert memory.get_profile() is None


def test_mixed_request_defers_and_discards_unsupported_additions(memory, semantic_json):
    question = "我是一名计算机专业的大二学生，想学人工智能。请给一句建议。"
    raw = semantic_json((question, {"major": "计算机", "grade": 2}))
    asks = []
    turn = prepare(memory, question, raw, lambda msg: asks.append(msg) or True)

    def generate():
        result = call(
            turn, "propose_profile_update", major="计算机", grade=2, research_direction="人工智能"
        )
        assert result["status"] == "skipped"
        assert not asks and memory.get_profile() is None
        return "建议从线性代数开始。"

    answer = turn.respond(generate)
    turn.offer_updates()
    assert len(asks) == 1 and "人工智能" not in asks[0]
    user = memory.get_profile()
    assert (user.major, user.grade, user.education_level) == (
        "计算机",
        2,
        EducationLevel.UNDERGRADUATE,
    )
    assert user.research_direction is None
    assert "建议从线性代数开始。" in answer and answer.count("本机已保存") == 1


@pytest.mark.parametrize("conflict", [False, True])
def test_extra_fields_and_conflicting_values_are_distinct(memory, semantic_json, conflict):
    q = "请记住我的个人资料，称呼填阿岑，专业填口腔医学。"
    raw = semantic_json((q, {"name": "阿岑", "major": "口腔医学"}))
    asks = []
    turn = prepare(memory, q, raw, lambda msg: asks.append(msg) or True)
    status = call(
        turn, "propose_profile_update", name="阿森" if conflict else "阿岑", college="医学院"
    )
    answer = turn.respond(lambda: "这处修改没有通过核验。")
    if conflict:
        assert status["status"] == "skipped" and not asks
        assert memory.get_profile() is None
    else:
        assert status["status"] == "saved" and len(asks) == 1
        assert "学院" not in asks[0]
        user = memory.get_profile()
        assert (user.name, user.major, user.college) == ("阿岑", "口腔医学", None)
        assert answer == "本机已保存个人资料（称呼、专业）。"


def test_new_nickname_replaces_only_old_name(memory, semantic_json):
    q = "以前大家叫我阿墨，往后请叫我麦苗。"
    memory.update_profile(name="阿墨")
    assert not validate_candidates(q, semantic_json((q, {"name": "阿墨"}))).profile
    raw = semantic_json(("往后请叫我麦苗", {"name": "麦苗"}))
    turn = prepare(memory, q, raw, lambda _: True)
    assert "已保存" in turn.respond(lambda: "好的，麦苗。")
    assert memory.get_profile().name == "麦苗"


def test_translation_as_technical_term_survives_denial_and_recall(memory, semantic_json):
    q = "我目前的研究方向是机器翻译。"
    raw = semantic_json((q, {"research_direction": "机器翻译"}))
    prepare(memory, q, raw, lambda _: True).respond(lambda: "好的。")
    q = "我现在的研究方向改成了语义匹配。"
    raw = semantic_json((q, {"research_direction": "语义匹配"}))
    assert "取消" in prepare(memory, q, raw, lambda _: False).respond(lambda: "好的。")
    turn = prepare(memory, "档案里我的研究方向是什么？只说名称。", confirm=lambda _: True)
    assert (
        call(turn, "get_user_profile", fields=["research_direction"])["research_direction"]
        == "机器翻译"
    )
    q = "请记住，我的研究方向是机器翻译，和原来一样。"
    raw = semantic_json((q, {"research_direction": "机器翻译"}))
    assert "无变化" in prepare(memory, q, raw).respond(lambda: "好的。")


def test_only_own_fact_is_evidence_and_slogan_is_kept(memory, semantic_json):
    q = "我主修会展经济与管理，课余在广播台做主持。帮我写个八个字以内的社团口号。"
    assert plan_intent(q).kind == "mixed" and "口号" not in plan_intent(q).source
    raw = semantic_json((q, {"major": "会展经济与管理", "name": "主持"}))
    turn = prepare(memory, q, raw, lambda _: True)
    answer = turn.respond(lambda: "声动校园，言出精彩。")
    assert answer == "声动校园，言出精彩。\n\n本机已保存个人资料（专业）。"
    assert memory.get_profile().major == "会展经济与管理"


@pytest.mark.parametrize(
    ("q", "focus", "rest"),
    [
        ("我习惯每段专注1.5小时，之后休息12分钟。", 90, 12),
        ("我通常学习一小时二十分钟，歇十分钟再继续。", 80, 10),
        ("我平时每轮专注1.25小时，休息0分钟。", 75, 0),
        ("我一般每次专注两小时零五分钟、休息一刻钟。", 125, 15),
    ],
)
def test_whole_duration_is_verified_before_committing(memory, semantic_json, q, focus, rest):
    values = {"focus_minutes": focus, "break_minutes": rest}
    asks = []
    turn = prepare(memory, q, semantic_json((q, values)), lambda msg: asks.append(msg) or True)
    turn.respond(lambda: "好的。")
    assert len(asks) == 1 and memory.get_preferences() == StudySettings(None, focus, rest)
    assert not validate_candidates(q, semantic_json((q, {"focus_minutes": rest}))).preferences


@pytest.mark.parametrize(
    ("duration", "guess"),
    [
        ("1.001小时", 60),
        ("1小时90分钟", 90),
        ("1.5小时10分钟", 100),
        ("1小时20分30秒", 80),
        ("4.5小时", 240),
        ("一小时二十分钟", 20),
    ],
)
def test_durations_cannot_be_rounded_or_split(semantic_json, duration, guess):
    q = f"我通常每段专注{duration}。"
    assert not validate_candidates(q, semantic_json((q, {"focus_minutes": guess}))).preferences


def test_answer_veto_stops_pending_write_including_fallback(memory, semantic_json):
    q = "我主修天文学。"
    data = json.loads(semantic_json((q, {"major": "天文学"})))
    raw = json.dumps({**data, "intent": "mixed"})
    turn = prepare(memory, q, raw)
    assert call(turn, "propose_profile_update", major="天文学")["status"] == "skipped"
    body = "这只是练习素材，不保存。"
    assert turn.respond(lambda: body) == body
    turn.offer_updates()
    assert call(turn, "propose_profile_update", major="天文学")["status"] == "skipped"
    assert not turn.write_summary and memory.get_profile() is None


@pytest.mark.parametrize("approved", [True, False])
def test_independent_calculation_and_authorization(memory, semantic_json, approved):
    fact = "我平时每段专注23分钟、休息4分钟"
    q = fact + "，五轮含中间休息是多久？只说分钟数。"
    assert plan_intent(q).source == fact
    raw = semantic_json((fact, {"focus_minutes": 23, "break_minutes": 4}))
    asks = []
    turn = prepare(memory, q, raw, lambda msg: asks.append(msg) or approved)
    answer = turn.respond(lambda: "119")
    assert answer.startswith("131\n\n") and len(asks) == 1
    if approved:
        assert "已保存" in answer and memory.get_preferences() == StudySettings(None, 23, 4)
    else:
        assert "取消" in answer and memory.get_preferences() == StudySettings()


def test_consultation_and_different_calculation_do_not_use_stored_minutes(memory, semantic_json):
    q = "我平时每段专注23分钟、休息4分钟合适吗？"
    turn = prepare(memory, q)
    assert turn.respond(lambda: "可以先试一轮。") == "可以先试一轮。"
    fact = "我平时每段专注23分钟、休息4分钟"
    raw = semantic_json((fact, {"focus_minutes": 23, "break_minutes": 4}))
    turn = prepare(memory, fact + "，五轮不含休息是多久？只说分钟数。", raw, lambda _: True)
    assert turn.respond(lambda: "115").startswith("115\n\n")


def test_requested_task_fields_cannot_become_facts(memory, semantic_json):
    q = "我主修文学。帮我写个口号，主修新闻学，研究方向是计算传播。"
    raw = semantic_json((q, {"major": "文学", "research_direction": "计算传播"}))
    turn = prepare(memory, q, raw, lambda _: True)
    turn.respond(lambda: "以笔写时代。")
    assert memory.get_profile().major == "文学"
    assert memory.get_profile().research_direction is None


@pytest.mark.parametrize(
    "q",
    [
        "我是一名研究生想学人工智能。",
        "我主修数学，想了解人工智能方向的课程。",
        "我平时每段专注23分钟、休息4分钟，只说合不合适？",
    ],
)
def test_interest_or_request_for_evaluation_is_not_a_fact(q, semantic_json):
    raw = semantic_json(
        (q, {"research_direction": "人工智能", "focus_minutes": 23, "break_minutes": 4})
    )
    result = validate_candidates(q, raw)
    assert not result.profile and not result.preferences


def test_generated_example_is_not_a_veto_of_the_users_own_fact(memory, semantic_json):
    q = "我主修软件工程。帮我写一个 Python 程序。"
    raw = semantic_json((q, {"major": "软件工程"}))
    turn = prepare(memory, q, raw, lambda _: True)
    body = '这是一个示例程序。\n```python\nprint("不保存")\n```'
    assert turn.respond(lambda: body) == body + "\n\n本机已保存个人资料（专业）。"
    assert memory.get_profile().major == "软件工程"


def test_committed_receipt_wins_without_stripping_code(memory, semantic_json):
    q = "我主修天文学。"
    code = '```python\nprint("不保存")\n```'

    def generate(messages):
        raw = semantic_json((q, {"major": "天文学"}))
        turn = prepare(memory, messages[-1]["content"], raw, lambda _: True)
        assert call(turn, "propose_profile_update", major="天文学")["status"] == "saved"
        return turn.respond(lambda: "我不会保存。\n" + code)

    answer = CampusAgent(generate, memory=memory).chat(q)
    assert answer == code + "\n\n本机已保存个人资料（专业）。"
    assert answer == memory.get_messages()[-1]["content"]
    assert memory.get_profile().major == "天文学"
