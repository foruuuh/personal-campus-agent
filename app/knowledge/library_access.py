"""图书馆办事页的结构化采集。只按站点文档结构切分，不处理用户问法。"""

import re

from bs4 import Tag


def text(tag: Tag) -> str:
    # 电话号码的后四位常常包在 <u> 中，不能在行内标签之间插入空格。
    return " ".join(tag.get_text().split())


def _groups(body: Tag) -> dict[str, list[Tag]]:
    groups: dict[str, list[Tag]] = {"": []}
    heading = ""
    for node in body.find_all(recursive=False):
        if node.name in {"h2", "h3", "h4", "h5", "h6"}:
            heading = text(node)
            groups.setdefault(heading, [])
        elif text(node):
            groups[heading].append(node)
    return groups


def _list_items(nodes: list[Tag]) -> list[Tag]:
    items = [
        item
        for node in nodes
        if node.name in {"ul", "ol"}
        for item in node.find_all("li", recursive=False)
    ]
    if not items:
        raise ValueError("找不到指南列表")
    return items


def _faq(body: Tag) -> tuple[str, ...]:
    groups = _groups(body)
    sections = []
    for heading in ("关于读者证", "校友或校外读者"):
        block = [heading]
        for item in _list_items(groups[heading]):
            # 只取外层列表项。一条解答可能附有多个子条件。
            full = text(item)
            question, sep, answer = full.partition("答：")
            if (
                not question.startswith("问：")
                or not question[2:].strip()
                or not sep
                or not answer.strip()
            ):
                raise ValueError("问答不完整")
            if heading == "校友或校外读者" and (usage := item.find("ul", recursive=False)):
                # 校友问答开头还沿用旧的门卫登记说明。只采集其下的馆内使用权限，
                # 入馆手续统一取自《出入馆管理办法》的入馆许可章节。
                full = question + "答：" + " ".join(text(li) for li in _list_items([usage]))
            # 合并同栏短问答，保留问题和完整回答；不跨栏目、不截取半条答案。
            if len(block) > 1 and len("\n".join([*block, full])) > 400:
                sections.append("\n".join(block))
                block = [heading]
            block.append(full)
        sections.append("\n".join(block))
    return tuple(sections)


def _card_materials(table: Tag) -> list[str]:
    """恢复五列逻辑表，把同一读者的阅览材料与外借材料放在一起。"""
    rows = table.select("tr")
    if not rows or [text(c) for c in rows[0].select("th, td")] != ["序号", "读者类型", "所需资料"]:
        raise ValueError("办证材料表头已变化")
    # 用原单元格填满其矩形区域，避免后续行的资料被错配给下一个身份。
    grid: list[dict[int, Tag]] = [{} for _ in rows[1:]]
    for i, tr in enumerate(rows[1:]):
        col = 0
        for cell in tr.find_all(["th", "td"], recursive=False):
            while col in grid[i]:
                col += 1
            width = int(cell.get("colspan", 1))
            height = int(cell.get("rowspan", 1))
            if width < 1 or height < 1 or col + width > 5 or i + height > len(grid):
                raise ValueError("办证材料表合并单元格越界")
            for row in grid[i : i + height]:
                for j in range(col, col + width):
                    if j in row:
                        raise ValueError("办证材料表合并单元格重叠")
                    row[j] = cell
            col += width

    groups: dict[str, dict[str, list[str]]] = {}
    for row in grid:
        if len(row) != 5 or not all(text(cell) for cell in row.values()):
            raise ValueError("办证材料表缺列")
        if row[3] is not row[4]:
            # 旧表末尾两列分开的是访客登记办法，入馆条件由现行出入馆管理办法提供。
            if text(row[1]) != "其他":
                raise ValueError("办证材料列结构已变化")
            continue
        people = groups.setdefault(text(row[1]), {})
        people.setdefault(text(row[2]), []).append(text(row[3]))
    if not {"学生", "教工或科研人员", "其他"}.issubset(groups):
        raise ValueError("缺少读者类别或办证材料")
    return [
        f"开通图书馆功能 · {group}所需资料\n"
        + "\n".join(f"{reader}：{'；'.join(items)}" for reader, items in people.items())
        for group, people in groups.items()
    ]


def _card(body: Tag) -> tuple[str, ...]:
    groups = _groups(body)
    opening = groups["开通图书馆功能"]
    table = body.find("table")
    duration = next((text(n) for n in opening if text(n).startswith("办理时限")), "")
    intro = " ".join(text(n) for n in groups[""] if n.name == "p")
    if not table or not duration or not intro:
        raise ValueError("缺少读者证说明、材料或时限")
    methods = "\n".join(text(li) for li in _list_items(opening))
    sections = [
        f"读者证与校园卡\n{intro}",
        f"开通图书馆功能\n{methods}\n{duration}",
        *_card_materials(table),
    ]
    for heading in ("延期", "挂失", "退证", "押金清退", "办理时间、地点、联系电话"):
        lines = [text(n) for n in groups[heading] if n.name in ("p", "ul", "ol")]
        if not lines:
            raise ValueError("缺少读者证业务内容")
        sections.append("\n".join([heading, *lines]))
    return tuple(sections)


def _policy(body: Tag) -> tuple[str, ...]:
    chapters = {}
    heading = ""
    for p in body.find_all("p", recursive=False):
        line = text(p)
        if re.match(r"^第[一二三四五六七八九十]+章", line):
            heading = line
            chapters.setdefault(heading, [])
        elif heading and line:
            chapters[heading].append(line)
    # 一章作为一个证据单元。入馆许可与同章的考试期、客流限制不可拆散。
    permits = chapters["第二章 入馆许可"]
    if (
        len(chapters) < 6
        or any(not rows for rows in chapters.values())
        or not all(any(t.startswith(f"第{i}条") for t in permits) for i in "四五六七八九")
    ):
        raise ValueError("入馆规定或例外条款不完整")
    return tuple("\n".join([title, *lines]) for title, lines in chapters.items())


def _contacts(body: Tag) -> tuple[str, ...]:
    groups = _groups(body)
    phones = [text(item) for item in _list_items(groups["咨询电话"])]
    mail = [text(n) for n in groups["Email"] if n.name == "p"]
    if (
        not all(re.search(r"(?<!\d)\d{8}(?!\d)", p) for p in phones)
        or not all(
            any(campus + desk in line for line in phones)
            for campus in ("北馆", "南馆", "中央图书馆")
            for desk in ("总咨询台", "门卫")
        )
        or not any("办证处" in p for p in phones)
        or not any("@" in x for x in mail)
    ):
        raise ValueError("咨询电话或邮箱不完整")
    # 直接保留各岗位列出的号码和明确标出的分机。页首的通用换算示例
    # 与部分岗位标注的分机不符，不能当作各馆号码表。
    return ("\n".join(["咨询电话", *phones]), "Email\n" + "\n".join(mail))


def _newcomer(body: Tag) -> tuple[str, ...]:
    groups = _groups(body)
    training = [text(item) for item in _list_items(groups["新生培训"])]
    desks = [text(item) for item in _list_items(groups["咨询与解答"]) if "：" in text(item)]
    if not all(any(desk in item for item in desks) for desk in ("总服务台", "参考咨询台")):
        raise ValueError("缺少咨询地点")
    return ("\n".join(["新生培训", *training]), "咨询与解答\n" + "\n".join(desks))


def _visit(body: Tag) -> tuple[str, ...]:
    info = "\n".join(text(n) for n in body.find_all("p", recursive=False))
    if "电话" not in info or "@" not in info:
        raise ValueError("参观联系信息不完整")
    return (info,)


ACCESS_PARSERS = {
    "S175": _faq,
    "S176A": _newcomer,
    "S179": _card,
    "S195": _policy,
    "S195A": _visit,
    "S199": _contacts,
}
