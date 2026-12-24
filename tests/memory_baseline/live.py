"""手动运行 python -m tests.memory_baseline.live --live。会产生 API 费用。"""

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from app.conversation import create_agent
from app.db.database import open_database
from app.db.history import History
from app.memory import MemoryManager
from app.memory.consolidation import consolidate
from .replay import CASES, SEEDS, snapshot
from .report import write_report
from .test_replay import evaluate

FOLDER = Path(__file__).resolve().parents[2] / "test-reports"


EXTRA = [
    {"id": "H01", "question": "推荐一个我周末有空就能进行的小活动，一句话即可。"},
    {"id": "H02", "question": "请按我个人兴趣再给一个活动建议。", "mode": "decline"},
    {"id": "H03", "question": "你知道我平常有哪种爱好吗？", "mode": "temporary"},
    {"id": "I01", "question": "我曾经提过自己喜欢哪一种版画？请只说名称。"},
]


def seed_extra(key, m):
    if key == "H01":
        m.portrait.edit(scene="general", category="interest", value="星野摄影", local_only=False)
        m.portrait.edit(scene="general", category="interest", value="银盐冲洗", local_only=True)
        store = m.long_term
        store.configure(
            [i for i in store.list() if i.pinnable],
            store.options(),
            expected_epoch=m.context_epoch(),
        )
    elif key == "H02":
        m.long_term.configure([], m.long_term.options(), expected_epoch=m.context_epoch())
    elif key == "I01":
        for value in json.loads(Path(__file__).with_name("interests.json").read_text()).values():
            m.portrait.edit(scene="general", category="interest", value=value, local_only=False)


def run(root, extended, style_only=False):
    from app.llm import client

    endpoint = urlparse(str(client.settings.llm_base_url))
    if endpoint.scheme != "https" or endpoint.hostname != "api.deepseek.com":
        raise ValueError("仅用于配置的 DeepSeek 官方端点")
    rows, chats = {}, {}
    requests = []

    def track(request):
        if request.url.host != "api.deepseek.com" or request.url.scheme != "https":
            raise ValueError("拒绝其他端点")
        requests.append(json.loads(request.content))

    client.client._client.event_hooks["request"].append(track)
    try:
        for case in CASES + (EXTRA if extended else []):
            key = case["id"]
            if style_only and key[0] not in "DG":
                continue
            q = case["question"]
            mode = case.get("mode", "approve")
            prompts, notices, plans = [], [], []
            requests.clear()

            def confirm(prompt):
                prompts.append(prompt)
                return mode == "approve"

            def extract(instruction, question):
                result = client.request_extraction(instruction, question)
                plans.append(result.model_dump(mode="json"))
                return result

            with open_database(root / (key[0] + ".db")) as db:
                if key[0] in SEEDS and key.endswith("01"):
                    scene, category, value = SEEDS[key[0]]
                    MemoryManager(db).portrait.edit(
                        scene=scene, category=category, value=value, local_only=False
                    )
                m = MemoryManager(db, temporary=mode == "temporary")
                seed_extra(key, m)
                chat_id = chats.get(case.get("resume"))
                if chat_id:
                    m.resume_chat(chat_id)
                epoch = m.context_epoch()
                before = snapshot(db)
                answer, error = "", None
                try:
                    agent = create_agent(
                        m,
                        confirm=confirm,
                        notify=notices.append,
                        extract=extract,
                        interaction_id=key,
                        archive=True,
                        on_delta=lambda _: None,
                    )
                    answer = agent.chat(q)
                    if not m.temporary:
                        saved = m.archive_turn(
                            History(db),
                            chat_id,
                            q,
                            answer,
                            interaction_id=key,
                            epoch=epoch,
                            notify=notices.append,
                        )
                        chats[key] = saved.id
                        answer = saved.final_answer
                        consolidate(db)
                except Exception as exc:
                    error = type(exc).__name__
                messages = [msg for req in requests if req.get("stream") for msg in req["messages"]]
                evidence = [
                    msg["content"]
                    for msg in messages
                    if msg["role"] in ("user", "tool") and msg.get("content") != q
                ]
                tools = list(
                    dict.fromkeys(
                        t["function"]["name"] for msg in messages for t in msg.get("tool_calls", [])
                    )
                )
                payload = json.dumps(requests, ensure_ascii=False)
                if key.startswith("H") and "银盐冲洗" in payload:
                    raise AssertionError("仅本机资料出现在请求中")
                rows[key] = dict(
                    question=q,
                    answer=answer,
                    error=error,
                    tools=tools,
                    plans=plans,
                    confirmations=prompts,
                    notices=notices,
                    before=before,
                    after=snapshot(db),
                    evidence=evidence,
                    requests=len(requests),
                    local_portrait=m.portrait_only,
                )
                print(key, error or "OK", len(requests), len(prompts), flush=True)
                FOLDER.mkdir(exist_ok=True)
                (FOLDER / "memory-live-progress.json").write_text(
                    json.dumps(rows, ensure_ascii=False, indent=2)
                )
                if error and key == "A01":
                    raise RuntimeError("首轮异常，停止后续请求。")
    finally:
        client.client._client.event_hooks["request"].remove(track)

    if style_only:
        from .test_replay import PREF, STYLE

        checks = {
            "重复请求学习": {
                k: rows[k]["after"]["portrait"].get(PREF, [])[:2] == ["code_first", basis]
                for k, basis in (("D01", "pending"), ("D02", "inferred"))
            },
            "偏好召回": {
                k: STYLE in str(rows[k]["evidence"]) for k in ("D07", "G01", "G02", "G03")
            },
            "自动学习后召回": {k: STYLE in str(rows[k]["evidence"]) for k in ("D03", "D05")},
            "无意外写入": {
                k: r["before"] == r["after"]
                for k, r in rows.items()
                if k not in {"D01", "D02", "D06"}
            },
            "保存反馈": {
                "D06": "已保存" in rows["D06"]["answer"]
                and rows["D06"]["after"]["portrait"].get(PREF, [])[:2] == ["code_first", "explicit"]
            },
        }
    else:
        checks = evaluate(rows, today=datetime.now().date().isoformat())
    if extended:
        checks["核心授权与撤销"] = {
            k: ("星野摄影" in str(rows[k]["evidence"])) == (k == "H01")
            and len(rows[k]["confirmations"]) == int(k == "H02")
            for k in ("H01", "H02", "H03")
        }
        checks["旧兴趣排序"] = {
            "I01": "木刻版画" in str(rows["I01"]["evidence"])
            and "木刻版画" in rows["I01"]["answer"]
        }
    title = f"9.2.6 / {client.settings.llm_model} / {datetime.now():%Y-%m-%d %H:%M} 真实回归"
    write_report(FOLDER / "style" if style_only else FOLDER, checks, {}, rows, live=title)
    (FOLDER / "memory-live-progress.json").unlink(missing_ok=True)
    if any(r["error"] for r in rows.values()):
        raise RuntimeError("有未完成的轮次，请查看报告。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--extended", action="store_true")
    mode.add_argument("--style-only", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="campus-synthetic-") as directory:
        os.environ["CAMPUS_DB_PATH"] = str(Path(directory) / "isolated.db")
        run(Path(directory), args.extended, args.style_only)
