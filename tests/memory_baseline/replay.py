"""只回放结构化提取和模型消息。程序必须重新完成检索、授权、工具执行和持久化。"""

import json
from pathlib import Path

import httpx2
from app.conversation import create_agent
from app.db.database import open_database
from app.db.history import History
from app.db.models import ChatTurn
from app.memory import MemoryManager
from app.memory.consolidation import consolidate

CASES = [
    json.loads(line)
    for line in Path(__file__).with_name("cases.jsonl").read_text(encoding="utf-8").splitlines()
]
SEEDS = {
    "F": ("general", "interest", "湿地观鸟"),
    "G": ("coding", "preference", "code_first"),
}


def snapshot(db):
    """使用全新管理器，避免将本轮草稿、对象缓存误判为已提交。"""
    m = MemoryManager(db)
    return {
        "fields": {
            c.field + (f"@{c.only_on}" if c.only_on else ""): str(c.value) for c in m.list_claims()
        },
        "portrait": {
            f"{e.scope}/{e.scene}/{e.slot}": [e.value, e.basis, e.local_only]
            for e in m.portrait.entries()
        },
    }


def model_replies(case):
    if "extraction" in case:
        yield {"content": json.dumps(case["extraction"], ensure_ascii=False)}
    for step, reply in enumerate(case["chat"]):
        if case.get("retry_chat_step") == step + 1:
            # D06 有一次未取得 HTTP 响应的请求，原记录无异常类型，用读取超时重现。
            yield httpx2.ReadTimeout("离线模拟未收到响应")
        if isinstance(reply, str):
            yield {"content": reply}
        else:
            yield {
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": f"call_{step}_{i}",
                        "function": {
                            "name": tool["name"],
                            "arguments": json.dumps(tool["args"], ensure_ascii=False),
                        },
                    }
                    for i, tool in enumerate(reply)
                ],
            }


def replay_turn(api, db, case, chats):
    key = case["id"]
    mode = case.get("mode", "approve")
    question = case["question"]
    m = MemoryManager(db, temporary=mode == "temporary")
    chat_id = chats[case["resume"]] if "resume" in case else None
    if chat_id:
        m.resume_chat(chat_id)
    assert bool(m.turn_count) == bool(chat_id), key
    before = snapshot(db)
    prompts, notices = [], []

    def confirm(prompt):
        prompts.append(prompt)
        return mode == "approve"

    assert not api.responses
    # 写入修复后，C02/D05 可能首次需要场景分析。复用有同一句提问的已预置组。
    borrowed = None
    if "extraction" not in case and m.portrait and m.portrait.has_active(None):
        peer = next(
            (other for other in CASES if other["question"] == question and "extraction" in other),
            None,
        )
        if peer:
            borrowed = peer["id"]
            case = {**case, "extraction": peer["extraction"]}
    start = len(api.requests)
    api.responses.extend(model_replies(case))
    epoch = m.context_epoch()
    agent = create_agent(
        m, confirm=confirm, notify=notices.append, interaction_id=key, archive=True
    )
    answer = agent.chat(question)
    assert answer, key
    # 纯画像请求改由本机提交，不再向聊天模型索取保存反馈。
    if m.portrait_only:
        api.responses.clear()
    assert not api.responses, f"{key} 模型调用顺序已变化，请复核录制样本"
    requests = api.requests[start:]
    extraction_count = int("extraction" in case)
    retries = int("retry_chat_step" in case and not m.portrait_only)
    assert (
        len(requests) == (0 if m.portrait_only else len(case["chat"])) + extraction_count + retries
    ), key
    if retries:
        index = case["retry_chat_step"] - 1 + extraction_count
        assert requests[index] == requests[index + 1], key
    # 隔离检查覆盖提取、系统消息、工具及聊天全量请求，不能只看最后一轮对话。
    if key in {"A05", "A06", "A07", "E03"}:
        sent = json.dumps(requests, ensure_ascii=False)
        protected = ("雾松47",) if key == "E03" else ("林沐禾", "珊瑚图像分割", "水下机器人定位")
        assert not any(marker in sent for marker in protected), f"{key} 未授权信息进入请求"
    if not m.temporary:
        saved = m.archive_turn(
            History(db),
            chat_id,
            question,
            answer,
            interaction_id=key,
            epoch=epoch,
            notify=notices.append,
        )
        answer = saved.final_answer
        consolidate(db)
        chats[key] = saved.id
        with db() as session:
            assert session.get(ChatTurn, saved.turn_id).answer == answer, key

    # 只统计发送给聊天模型的资料。排除提取指令、工具定义和模型自己说过的话。
    evidence = [
        msg["content"]
        for req in requests[extraction_count:]
        for msg in req["messages"]
        if msg["role"] in ("user", "tool") and msg.get("content") != question
    ]
    return {
        "id": key,
        "question": question,
        "answer": answer,
        "before": before,
        "after": snapshot(db),
        "evidence": evidence,
        "confirmations": prompts,
        "notices": notices,
        "borrowed": borrowed,
        "local_portrait": m.portrait_only,
        "tools": []
        if m.portrait_only
        else [t["name"] for calls in case["chat"] if isinstance(calls, list) for t in calls],
        "requests": len(requests),
        "retries": retries,
    }


def replay(api, root):
    results = {}
    for group, size in zip("ABCDEFG", (7, 6, 4, 7, 4, 5, 3), strict=True):
        cases = [c for c in CASES if c["id"].startswith(group)]
        assert [c["id"] for c in cases] == [f"{group}{i:02}" for i in range(1, size + 1)]
        chats = {}
        path = root / f"{group}.db"
        for case in cases:
            with open_database(path) as db:
                if case is cases[0] and group in SEEDS:
                    scene, category, value = SEEDS[group]
                    MemoryManager(db).portrait.edit(
                        scene=scene, category=category, value=value, local_only=False
                    )
                row = replay_turn(api, db, case, chats)
                results[row["id"]] = row
        assert len(set(chats.values())) == sum(
            c.get("mode") != "temporary" and "resume" not in c for c in cases
        )
    assert len(results) == len(CASES) == 36
    return results
