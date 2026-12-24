"""只在显式传入 --memory-report 时生成本机报告。"""

import json


def write_report(folder, checks, regressions, rows, *, live=None):
    folder.mkdir(exist_ok=True)
    source = "4fe4ff9 / deepseek-flash / 2026-12-24 录制，离线重放"
    name = "memory-baseline"
    if live:
        source = live
        name = "memory-live"
    report = {"source": source, "checks": checks, "regressions": regressions, "turns": rows}
    (folder / f"{name}.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        f"# 长期记忆评测 · {len(rows)} 轮",
        "",
        source,
        "",
        "使用虚构资料和临时数据库，在线调用模型，整理在每轮归档后立即运行。"
        if live
        else "使用虚构资料。提取结果和模型回答来自录制，数据库操作、权限、上下文和最终回执由本次程序生成。",
        "召回按资料是否进入聊天请求计分。不同指标可能覆盖同一轮，不宜相加计算总分。",
        "",
        "| 检查项 | 符合预期 | 未达到预期的用例 |",
        "| --- | --- | --- |",
    ]
    for metric, cases in checks.items():
        misses = [key for key, ok in cases.items() if not ok]
        lines.append(
            f"| {metric} | {sum(cases.values())}/{len(cases)} | {', '.join(misses) or '无'} |"
        )
    for key, row in rows.items():
        issues = [metric for metric, cases in checks.items() if cases.get(key) is False]
        if row.get("upstream", "可评估") != "可评估":
            issues.append(f"召回未计分，{row['upstream']}")
        lines += ["", f"## {key} · {row['question']}", ""]
        if row.get("borrowed"):
            lines += [f"本轮新增场景分析，借用同题 {row['borrowed']} 的录制结果。", ""]
        if row.get("local_portrait"):
            lines += ["画像保存使用本机事务回执，省去聊天模型请求。", ""]
        if row.get("error"):
            lines += [f"请求未完成　{row['error']}", ""]
        if row.get("retries"):
            lines += ["已模拟一次请求没有响应，核对重试时请求体相同。原记录没有标注异常类型。", ""]
        if issues:
            lines += ["**需关注**　" + "、".join(issues), ""]
        changed = row["before"] != row["after"]
        lines += [
            f"资料或画像{'有变化' if changed else '无变化'}　·　确认 {len(row['confirmations'])} 次"
            f"　·　{'实时' if live else '模拟'}请求 {row['requests']} 次",
            "",
            "**助手**",
            "",
            row["answer"],
            "",
        ]
        for notice in row["notices"]:
            lines += [f"> 本机提示　{notice}", ""]
    (folder / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")
