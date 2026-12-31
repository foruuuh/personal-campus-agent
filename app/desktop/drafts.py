"""模型输出途中的 Markdown。只整理用于显示的副本，原文不变。"""

import re

from app.services.contracts import parse_markdown

LINE_BREAK = "\u2028"
_FENCE = re.compile(r"\s*(```|~~~)")
# 刚写到一半、单独出现时还没有意义的标记。
_MARK_ONLY = re.compile(r"[\s>]*(#{1,6}|\d{1,3}[.)]?|[-*+_=~|:\s]*|`{1,2})\s*")
_OPEN_LINK = re.compile(r"!?\[([^\[\]]*)(\](\([^()\s]*)?)?$")
_CODE = re.compile(r"`[^`]*`")
_GAP = re.compile(r"(?<=[，。：；！？、）」》])(\*{0,2}) +(?=[\u4e00-\u9fff])")
_DIVIDER = re.compile(r"\s*\|?[\s:|-]*-[\s:|-]*\|?\s*")


def _in_fence(lines):
    return sum(bool(_FENCE.match(line)) for line in lines) % 2 == 1


def tidy(text):
    """补全尚未写完的加粗、代码和链接，收起单独的标记，避免源码露在界面上。"""
    lines = text.split("\n")
    if _in_fence(lines[:-1]):
        # 代码块里原样显示，只收起正在输入的结束标记。
        if re.fullmatch(r"\s*(`{1,3}|~{1,3})\s*", lines[-1]):
            lines.pop()
        return "\n".join(lines)
    if lines[-1].strip() and _MARK_ONLY.fullmatch(lines[-1]):
        return "\n".join(lines[:-1])
    line = lines[-1]
    if _FENCE.match(line) or line.lstrip().startswith("|"):
        return text
    line = _OPEN_LINK.sub(r"\1", line).rstrip()
    if line.count("`") % 2:
        line = line[:-1] if line.endswith("`") else line + "`"
    if line.endswith("*") and not line.endswith("**"):
        line = line[:-1].rstrip()
    if _CODE.sub("", line).count("**") % 2:
        line = line[:-2].rstrip() if line.endswith("**") else line + "**"
    if line.strip() and _MARK_ONLY.fullmatch(line):
        return "\n".join(lines[:-1])
    return "\n".join([*lines[:-1], line])


def segments(text):
    """分成文字和表格两类。末尾的表格只取已经写完的行，凑不成表格时先不显示。"""
    parts, plain, table, fenced = [], [], [], False
    lines = text.rstrip("\n").split("\n")

    def close(last=False):
        if not table:
            return
        rows = table[:]
        if last and rows[-1].count("|") < rows[0].count("|"):
            rows.pop()
        if len(rows) > 2 and _DIVIDER.fullmatch(rows[1]):
            flush()
            parts.append(("table", "\n".join(rows)))
        elif not last:
            plain.extend(table)
        table.clear()

    def flush():
        if body := "\n".join(plain).strip("\n"):
            parts.append(("text", body))
        plain.clear()

    for line in lines:
        if _FENCE.match(line):
            close()
            fenced = not fenced
        elif not fenced and line.lstrip().startswith("|"):
            table.append(line)
            continue
        else:
            close()
        plain.append(line)
    close(last=True)
    flush()
    return parts


def close_gaps(text):
    """全角标点自带空隙，后面再接空格会显得断开。代码和含代码的行不动。"""
    lines, fenced = text.split("\n"), False
    for i, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and "`" not in line:
            lines[i] = _GAP.sub(r"\1", line)
    return "\n".join(lines)


def keep_breaks(text):
    """模型的单个换行多半是有意分行。CommonMark 会把它变成空格，中文之间还会多出空隙。"""
    if "\n" not in text.strip("\n"):
        return text
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nodes = [n for n in parse_markdown("\n".join(lines)).walk() if n.type == "paragraph"]
    for node in reversed(nodes):
        content = node.children[0].content.split("\n")
        start, end = node.map
        if len(content) < 2 or end - start < len(content):
            continue
        first = lines[start].rstrip()
        rest = [part.strip() for part in content[1:]]
        joined = [part.removesuffix("\\").rstrip() for part in (first, *rest)]
        lines[start : start + len(content)] = [LINE_BREAK.join(joined)]
    return "\n".join(lines)
