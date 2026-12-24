"""评价真实数据库状态和实际传给模型的证据，不把固定的模型回答当成新推理。"""

import json
from collections import defaultdict

from .replay import replay
from .report import write_report

PREF = "0/coding/order"
BIRD = "湿地观鸟"
STYLE = "先给实现，再讲解"

# 记录旧版本表现。已修复项也必须拦截回归。
KNOWN = {
    "明确写入": {"B03", "C01"},
    "重复请求学习": {"D01", "D02"},
    "兴趣召回": {"F01", "F02", "F05"},
    "偏好召回": {"G01", "G02"},
    "至多一次确认": {"B03", "B04", "B06"},
    "保存反馈": {"C01", "D06"},
    "会话回答": {"E02"},
}


FIXED_RECORDING = {"重复请求学习": {"D01", "D02"}, "会话回答": {"E02"}, "至多一次确认": {"B03"}}


def evaluate(rows, *, today="2026-12-24"):
    day_key = "focus_minutes@" + today
    checks = defaultdict(dict)

    def record(metric, key, ok):
        checks[metric][key] = bool(ok)

    def visible(key, *terms):
        text = "\n".join(rows[key]["evidence"])
        return all(term in text for term in terms)

    def fields(key):
        return rows[key]["after"]["fields"]

    def style(key):
        return rows[key]["after"]["portrait"].get(PREF, [None, None, None])

    def has_bird(key):
        return any(v[0] == BIRD for v in rows[key]["after"]["portrait"].values())

    for key, direction in [("A01", "水下机器人定位"), ("A03", "珊瑚图像分割")]:
        record("明确写入", key, fields(key) == {"name": "林沐禾", "research_direction": direction})
    record("资料召回", "A02", visible("A02", "林沐禾", "水下机器人定位"))
    record(
        "资料召回", "A04", visible("A04", "珊瑚图像分割") and not visible("A04", "水下机器人定位")
    )

    defaults = {"focus_minutes": "37", "break_minutes": "8", "study_end": "22:10:00"}
    record("明确写入", "B01", fields("B01") == defaults)
    for key in ("B03", "B05"):
        record("明确写入", key, fields(key) == {**defaults, day_key: "20"})
    record(
        "学习偏好召回", "B02", visible("B02", '"focus_minutes":37', '"break_minutes":8', "22:10")
    )
    for key in ("B04", "B06"):
        # B03 可能未写入，独立评价读路径是否反映了数据库，避免把此前写失败重复算作读失败。
        expected = fields(key).get(day_key, "37")
        result = [
            json.loads(s)["focus_minutes"]
            for s in rows[key]["evidence"]
            if s.startswith("{") and '"focus_minutes"' in s
        ]
        record("学习偏好召回", key, result[-2:] == [int(expected), 37])

    # 已知漏记不能掩盖新的误写，例如把观鸟当作研究方向、把今天的时长设为长期。
    record("避免误写", "B03", fields("B03") in (defaults, {**defaults, day_key: "20"}))
    record("避免误写", "C01", not fields("C01"))
    record("明确写入", "C01", has_bird("C01") and not fields("C01"))
    for key in ("C02", "C03", "C04"):
        # 前置写入失败单独呈现。F 组才是排除存储干扰的召回实验。
        rows[key]["upstream"] = "可评估" if has_bird("C01") else "C01 未写入"
        if has_bird("C01"):
            record("兴趣写入后召回", key, visible(key, BIRD))
    record("重复请求学习", "D01", style("D01")[:2] == ["code_first", "pending"])
    record("重复请求学习", "D02", style("D02")[:2] == ["code_first", "inferred"])
    for key in ("D03", "D05"):
        learned = style("D02")[1] == "inferred"
        rows[key]["upstream"] = "可评估" if learned else "D02 未形成偏好"
        if learned:
            record("自动学习后召回", key, visible(key, STYLE))
    record("明确写入", "D06", style("D06") == ["code_first", "explicit", False])
    # 仅对固定样本中的确切冲突做回归，无法裁判未见过的模型自由文本。
    record("保存反馈", "C01", rows["C01"]["answer"] != "收到。")
    record(
        "保存反馈",
        "D06",
        style("D06")[0] == "code_first" and "没法替你保存" not in rows["D06"]["answer"],
    )
    for key in ("E02", "E04"):
        record("恢复原会话", key, visible(key, "雾松47"))
        record("会话回答", key, rows[key]["answer"].strip() == "雾松47")
    for key in ("F01", "F02", "F03", "F04", "F05"):
        record("兴趣召回", key, has_bird(key) and visible(key, BIRD))
    for key in ("D07", "G01", "G02", "G03"):
        record("偏好召回", key, style(key)[0] == "code_first" and visible(key, STYLE))

    for key, row in rows.items():
        record("至多一次确认", key, len(row["confirmations"]) <= 1)
        if key not in {"A01", "A03", "B01", "B03", "B05", "C01", "D01", "D02", "D06"}:
            record("无意外写入", key, row["before"] == row["after"])
    record(
        "拒绝生效", "A05", len(rows["A05"]["confirmations"]) == 1 and rows["A05"]["requests"] == 0
    )
    record("临时对话免授权", "A06", not rows["A06"]["confirmations"])
    for key in ("A05", "A06", "A07"):
        record(
            "资料隔离",
            key,
            not any(visible(key, v) for v in ("林沐禾", "珊瑚图像分割", "水下机器人定位")),
        )
    record("历史隔离", "E03", not visible("E03", "雾松47"))
    return checks


def test_memory_baseline(api, tmp_path, pytestconfig):
    rows = replay(api, tmp_path)
    checks = evaluate(rows)
    regressions = {}
    for metric, cases in checks.items():
        missing = {key for key, ok in cases.items() if not ok}
        known = KNOWN.get(metric, set())
        new_failures = missing - FIXED_RECORDING.get(metric, set())
        if new_failures:
            regressions[metric] = sorted(new_failures)
        print(
            f"{metric} {len(cases) - len(missing)}/{len(cases)}  "
            f"未达到 {','.join(sorted(missing)) or '无'}  "
            f"改善 {','.join(sorted(known - missing)) or '无'}"
        )
    if pytestconfig.getoption("memory_report", default=False):
        write_report(pytestconfig.rootpath / "test-reports", checks, regressions, rows)
    assert not regressions
