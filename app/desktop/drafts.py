"""模型输出途中的 Markdown。只整理用于显示的副本，原文不变。"""

import re

from app.desktop.formula import typeset
from app.services.contracts import parse_markdown

LINE_BREAK = "\u2028"
# 公式在 Markdown 里先用单个私有字符占位，排版后换成图形。
_FIRST_MARK = 0xE000
_FENCE = re.compile(r"\s*(```|~~~)")
# 刚写到一半、单独出现时还没有意义的标记。
_MARK_ONLY = re.compile(r"[\s>]*(#{1,6}|\d{1,3}[.)]?|[-*+_=~|:\s]*|`{1,2})\s*")
_OPEN_LINK = re.compile(r"(?<!\\)!?\[([^\[\]]*)(\](\([^()\s]*)?)?$")
_CODE = re.compile(r"`[^`]*`")
_GAP = re.compile(r"(?<=[，。：；！？、）」》])(\*{0,2}) +(?=[\u4e00-\u9fff])")
_DIVIDER = re.compile(r"\s*\|?[\s:|-]*-[\s:|-]*\|?\s*")
_RULE = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*")
_HEADING = re.compile(r" {0,3}#{1,6}\s")
_BR = re.compile(r"[ \t]*<br\s*/?>[ \t]*", re.I)
_MATH_BLOCK = re.compile(r"\\\[(.+?)\\\]|\$\$(.+?)\$\$", re.S)
# 单个 $ 也用于金额和变量名，只认紧贴内容、两侧不接字母数字的一对。
_MATH_INLINE = re.compile(
    r"\\\((.+?)\\\)|(?<![\w$\\])\$(?![\s$])((?:\\(?:text|mathrm|textbf)\{[^{}$\n]*\}|[^$\n\u4e00-\u9fff])+?)(?<![\s\\])\$(?![\w$])",
    re.A,
)
_OPEN_MATH = re.compile(
    r"\\\((?:(?!\\\)).)*$|(?<![\w$\\])\$(?![\s\d$])[^$\u4e00-\u9fff]{0,120}$", re.A
)
# 只写出开头的转义符、<br> 和 $$。
_HALF = re.compile(r"(?<!\\)\\$|<(?:b(?:r\s*/?)?)?$")


def _outside_code(text, change):
    """只改正文，围栏代码和行内代码原样保留。"""
    parts, plain, fenced = [], [], False

    def flush():
        if plain:
            body = "\n".join(plain)
            pieces, at = [], 0
            for code in _CODE.finditer(body):
                pieces += [change(body[at : code.start()]), code.group()]
                at = code.end()
            parts.append("".join([*pieces, change(body[at:])]))
            plain.clear()

    for line in text.split("\n"):
        if fence := bool(_FENCE.match(line)):
            fenced = not fenced
        if fence or fenced:
            flush()
            parts.append(line)
        else:
            plain.append(line)
    flush()
    return "\n".join(parts)


def polish(text):
    """返回适合显示的文字和其中的公式。公式换成占位字符，<br> 换成换行，多余的分隔线去掉。"""
    formulas = {}

    def mark(hit, display):
        source = (hit[1] or hit[2]).strip()
        if typeset(source, display) is None:
            return f"\n\n```latex\n{source}\n```\n\n" if display else f"`{source}`"
        code = _FIRST_MARK + len(formulas)
        while chr(code) in text or chr(code) in formulas:
            code += 1
        formulas[chr(code)] = source, display
        return f"\n\n{chr(code)}\n\n" if display else chr(code)

    if "\\[" in text or "$$" in text:
        text = _outside_code(text, lambda s: _MATH_BLOCK.sub(lambda hit: mark(hit, True), s))
    if "\\(" in text or "$" in text:
        text = _outside_code(text, lambda s: _MATH_INLINE.sub(lambda hit: mark(hit, False), s))
    if "<" in text:
        text = _outside_code(text, lambda s: _BR.sub(LINE_BREAK, s))
    lines, fenced, shown = text.split("\n"), False, []
    for i, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
        if fenced or not _RULE.fullmatch(line):
            shown.append(line)
            continue
        before = next((s for s in reversed(shown) if s.strip()), "")
        after = next((s for s in lines[i + 1 :] if s.strip()), "")
        if not before or not after or _HEADING.match(before) or _HEADING.match(after):
            shown.append("")
        elif not _RULE.fullmatch(after):
            # 紧跟正文的 --- 在标准语法里会把上一行变成标题。
            shown += ["", "---", ""]
    return "\n".join(shown), formulas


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
    if "`" not in lines[-1]:
        lines[-1] = _HALF.sub("", lines[-1])
        text = "\n".join(lines)
    # 公式写完再显示，避免先露出源码。
    for opening, closing in (("\\[", "\\]"), ("$$", "$$")):
        head, found, tail = text.rpartition(opening)
        unfinished = text.count("$$") % 2 if opening == closing else closing not in tail
        if found and unfinished and not _in_fence(head.split("\n")):
            return tidy(head.rstrip())
    if "`" not in lines[-1]:
        closed = _MATH_INLINE.sub(lambda hit: "\0" * len(hit[0]), lines[-1])
        if hit := _OPEN_MATH.search(closed):
            lines[-1] = lines[-1][: hit.start()]
            text = "\n".join(lines)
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
