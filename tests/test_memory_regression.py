"""6.5.3 的边界样本。模拟模型的候选与回答，实际执行确认、写入和读回。"""

import json
from datetime import date

import pytest

from app.agent import CampusAgent
from app.db.database import open_database
from app.db.models import EducationLevel
from app.db.profiles import StudySettings
from app.memory import MemoryManager
from app.memory.extractor import MemoryDraft
from app.memory.semantic import semantic_draft, validate_candidates
from app.memory.tools import MemoryTurn


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "isolated.db") as sessions:
        yield MemoryManager(sessions, user_id=1)


def prepare(memory, question, request, confirm=pytest.fail, *, extract=True):
    turn = MemoryTurn(
        memory,
        today=date(2026, 12, 22),
        semantic_request=request,
        confirm=confirm,
        notify=lambda _: None,
    )
    turn.prepare_messages(
        [{"role": "system", "content": "测试"}, {"role": "user", "content": question}],
        auto_recall=False,
        auto_extract=extract,
    )
    return turn


@pytest.mark.parametrize(
    "q",
    [
        "我叫南琦，我是会计学专业的学生。这是注册页的占位文案，帮我压到15个字。",
        "桌游里我叫桃枝，是考古学专业的大四学生，帮我想个角色口号。",
        "我每天跑步30分钟，放松10分钟。",
        "我每天看剧四十五分钟，休息五分钟再接着看。",
        "请原样输出这几个字：我主修农业工程。",
        "请记住我的游戏角色叫小满，主修生物。",
        "做分词练习用：我叫陆沉，我的专业是新闻学。请用斜杠分词。",
        "帮我把下面的例句照抄一遍：我主修护理学。",
        "我每天健身专注三十分钟，休息5分钟，请记住。",
        "我同桌学历史，我学的是审计学。别保存我的专业。",
    ],
)
@pytest.mark.parametrize("extract", [True, False])
def test_exclusions_block_automatic_and_explicit_tool_writes(memory, q, extract):
    memory.update_profile(name="小禾", major="统计学")
    memory.set_preferences(focus_minutes=45, break_minutes=6)
    turn = prepare(memory, q, pytest.fail, extract=extract)
    for tool, args in [
        ("propose_profile_update", {"major": "农业工程"}),
        ("propose_preference_update", {"scope": "长期", "break_minutes": 5}),
    ]:
        assert json.loads(turn.tools.execute(tool, json.dumps(args)))["status"] == "skipped"
    turn.respond(lambda: "处理好了。")
    assert memory.get_profile().major == "统计学"
    assert memory.get_preferences() == StudySettings(None, 45, 6)


@pytest.mark.parametrize(
    ("q", "values"),
    [
        ("在社团大家喊我团子，你往后也喊我团子就好。", {"name": "团子"}),
        ("平时叫我 Mira 就行，同学们也这么叫我。", {"name": "Mira"}),
        ("请把我的常用称呼记为“小满月”。", {"name": "小满月"}),
        ("以后别叫我禾苗了，叫我青芽就好。", {"name": "青芽"}),
        ("咱叫阿沐，往后就这么称呼咱。", {"name": "阿沐"}),
        ("我读书的学校叫松湾大学。", {"university": "松湾大学"}),
        ("专业是工程力学，帮忙记到个人档案里。", {"major": "工程力学"}),
        ("我同桌学财务管理，我学的是审计学。", {"major": "审计学"}),
        ("我主修工业设计，周二会去旁听一节美术史。", {"major": "工业设计"}),
        (
            "我的专业 ： 食品科学与工程 。我的称呼 ： 小柚 。",
            {"major": "食品科学与工程", "name": "小柚"},
        ),
        ("我现在博二，开题刚过。", {"grade": 2, "education_level": "phd"}),
    ],
)
def test_own_profile_even_with_other_context(q, values, semantic_json):
    raw = semantic_json((q, values))
    assert semantic_draft(q, lambda *_: raw) == MemoryDraft(profile=values)


@pytest.mark.parametrize(
    ("q", "values"),
    [
        ("我平时每轮专注一小时，休息一刻钟。", {"focus_minutes": 60, "break_minutes": 15}),
        ("我每天习惯专注一个半小时，然后休息十分钟。", {"focus_minutes": 90, "break_minutes": 10}),
        ("我通常专注两个半小时，休息两刻钟。", {"focus_minutes": 150, "break_minutes": 30}),
        (
            "我的固定学习节奏是每段专注 42 min，休息 8 min。",
            {"focus_minutes": 42, "break_minutes": 8},
        ),
        ("我习惯每轮专注25分、休息5分。", {"focus_minutes": 25, "break_minutes": 5}),
        ("我的长期休息时间改成每轮之间4分钟，专注时长照旧。", {"break_minutes": 4}),
        ("我平常一轮学习二十分钟，轮间不休息。", {"focus_minutes": 20, "break_minutes": 0}),
        ("我每天学习到晚上九点四十就收工。", {"study_end": "21:40"}),
        (
            "我通常每次专注44分钟、休息6分钟，今天借了3本书。",
            {"focus_minutes": 44, "break_minutes": 6},
        ),
        (
            "我同学每轮学60分钟。我一般每轮专注27分钟，休息4分钟。",
            {"focus_minutes": 27, "break_minutes": 4},
        ),
        ("以前我每轮专注40分钟，现在我固定每轮专注55分钟。", {"focus_minutes": 55}),
        (
            "我的番茄钟常年固定用 50/10，单位是分钟，前面专注后面休息。",
            {"focus_minutes": 50, "break_minutes": 10},
        ),
    ],
)
def test_validate_units_and_scope(q, values, semantic_json):
    raw = semantic_json((q, values))
    assert semantic_draft(q, lambda *_: raw) == MemoryDraft(preferences=values)


@pytest.mark.parametrize(
    ("q", "bad"),
    [
        ("我同桌学财务管理，我学的是审计学。", {"major": "财务管理"}),
        ("以前我每轮专注40分钟，现在我固定每轮专注55分钟。", {"focus_minutes": 40}),
        ("我每天跑步40分钟，放松10分钟。我每天看书30分钟。", {"break_minutes": 10}),
        ("我每天专注一小时，休息一刻钟。", {"focus_minutes": 15, "break_minutes": 60}),
        ("我每天学习一个半小时，休息5分钟。", {"focus_minutes": 30}),
        ("我每天健身。每次休息8分钟。", {"break_minutes": 8}),
        ("我每天专注45秒，休息8秒。", {"focus_minutes": 45, "break_minutes": 8}),
        ("我每天用番茄钟 40/5。", {"focus_minutes": 40, "break_minutes": 5}),
        ("我每天专注四个半小时。", {"focus_minutes": 270}),
        ("我今天专注28分钟。我叫云杉。", {"focus_minutes": 28}),
        ("我过去的名字叫小北，现在叫我小南。", {"name": "小北"}),
    ],
)
def test_filtered_values_cannot_reenter_via_combined_evidence(q, bad, semantic_json):
    assert validate_candidates(q, semantic_json((q, bad))) == MemoryDraft()


def test_compact_grade_needs_accepted_grade_and_respects_degree_veto(semantic_json):
    q = "我是一名计算机专业的大二学生，想学人工智能。"
    raw = semantic_json((q, {"major": "计算机", "grade": 2}))
    assert validate_candidates(q, raw).profile["education_level"] == EducationLevel.UNDERGRADUATE
    assert not validate_candidates(q, '{"candidates":[]}').profile
    payload = json.loads(
        semantic_json((q, {"grade": 2}), (q, {"education_level": "undergraduate"}))
    )
    payload["candidates"][1]["should_save"] = False
    assert validate_candidates(q, json.dumps(payload)).profile == {"grade": 2}
    q = "我现在是二年级。"
    assert validate_candidates(q, semantic_json((q, {"grade": 2}))).profile == {"grade": 2}


def test_joint_evidence_real_commit_restart_and_partial_change(tmp_path, semantic_json):
    path = tmp_path / "restart.db"
    q = "我叫秋棠。我通常每段专注43分钟，休息6分钟。"
    raw = semantic_json((q, {"name": "秋棠", "focus_minutes": 43, "break_minutes": 6}))
    prompts = []
    with open_database(path) as sessions:
        memory = MemoryManager(sessions, user_id=1)
        turn = prepare(memory, q, lambda *_: raw, lambda s: prompts.append(s) or True)
        reply = turn.respond(lambda: "已保存。")
        assert len(prompts) == 2 and reply.count("本机已保存") == 2
        assert all(label in reply for label in ["称呼", "专注分钟数", "休息分钟数"])
    with open_database(path) as sessions:
        memory = MemoryManager(sessions, user_id=1)
        assert memory.get_profile().name == "秋棠"
        assert memory.get_stored_preferences(None) == StudySettings(None, 43, 6)
        repeat = prepare(memory, q, lambda *_: raw)
        assert "无变化" in repeat.respond(lambda: "我记下了。")
        q = "我的专业是播音与主持艺术。我平时每段专注48分钟，休息6分钟。"
        raw = semantic_json(
            (q, {"major": "播音与主持艺术", "focus_minutes": 48, "break_minutes": 6})
        )

        def pick(s):
            prompts.append(s)
            return "个人资料" in s

        reply = prepare(memory, q, lambda *_: raw, pick).respond(lambda: "我已经全部保存好了。")
        assert len(prompts) == 4 and "休息" not in prompts[-1]
        assert "已保存个人资料（专业）" in reply and "已取消保存长期学习偏好" in reply
        assert memory.get_profile().major == "播音与主持艺术"
        assert memory.get_preferences() == StudySettings(None, 43, 6)


@pytest.mark.parametrize(
    "claim",
    [
        "你读书的学校是松湾大学，我记下了。",
        "你的固定节奏我已记下：42 分钟。",
        "我可以帮你提议保存到个人档案的专业字段，稍后终端会让你确认。",
        "好的，青芽，以后就这么称呼你。",
        "本机已保存个人资料。",
        "我已帮你存入长期记忆。",
    ],
)
def test_no_receipt_no_promise_in_answer_or_history(memory, claim):
    def generate(messages):
        turn = prepare(memory, messages[-1]["content"], lambda *_: '{"candidates":[]}')
        return turn.respond(lambda: "两轮共 65 分钟。" + claim)

    answer = CampusAgent(generate, memory=memory).chat("我主修数学。请计算两轮用时。")
    assert "两轮共 65 分钟" in answer and "本轮未写入长期记忆" in answer
    assert claim not in answer and answer == memory.get_messages()[-1]["content"]
    assert memory.get_profile() is None


def test_unsaved_does_not_rewrite_unrelated_advice_or_lookup(memory):
    turn = prepare(memory, "怎么保存文件？", pytest.fail)
    for text in [
        "你可以把代码保存为 main.py。",
        "你之前保存的专业是数学。",
        "记住这个公式就好。",
        "这里是代码。\n```\nprint('我记下了。')\n```",
    ]:
        assert turn.finalize_reply(text) == text


def test_refusal_stops_both_categories_with_explicit_result(memory, semantic_json):
    q = "我叫棉花糖。我平时每次专注41分钟，休息2分钟。"
    raw = semantic_json((q, {"name": "棉花糖", "focus_minutes": 41, "break_minutes": 2}))
    prompts = []
    turn = prepare(memory, q, lambda *_: raw, lambda msg: prompts.append(msg) or False)
    reply = turn.respond(lambda: "我已经全部保存好了。")
    assert len(prompts) == 1
    assert "已取消保存个人资料。本轮学习偏好未更新。" in reply
    assert "保存好了" not in reply
    assert memory.get_profile() is None and memory.get_preferences() == StudySettings()


def test_filtered_claim_preserves_following_calculation(memory):
    turn = prepare(memory, "专业是物理，帮忙记入个人档案。", lambda *_: '{"candidates":[]}')
    result = turn.respond(lambda: "我记下了，两轮共 65 分钟。我已更新你的专业。")
    assert result == "两轮共 65 分钟。\n\n本轮未写入长期记忆。"


def test_no_stale_minute_echo_in_memory_statement(memory, semantic_json):
    q = "我通常每次专注44分钟、休息6分钟，今天借了3本书。"
    raw = semantic_json((q, {"focus_minutes": 44, "break_minutes": 6}))
    turn = prepare(memory, q, lambda *_: raw, lambda _: True)
    result = turn.respond(lambda: "学45分钟、休息6分钟这个节奏不错。")
    assert "45" not in result and "专注分钟数" in result
    assert memory.get_preferences() == StudySettings(None, 44, 6)


def test_requested_activity_cannot_change_preferences(memory):
    q = "我每天看剧四十五分钟，休息五分钟再接着看。"
    turn = prepare(memory, q, pytest.fail)
    answer = turn.respond(lambda: "需要我帮你把这些记录为长期偏好，还是只想聊聊？")
    assert "需要我" not in answer and not turn.write_summary
    assert memory.get_profile() is None
