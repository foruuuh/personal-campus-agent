"""把展示行一次性绑定到工具提供的引用。仅保存 ID 和版本，不保存标题或回答。"""

import re
from collections.abc import Iterable

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode
from pydantic import ConfigDict, RootModel, model_validator

type TaskRef = tuple[int, int]

_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table")
TASK_COLUMNS = frozenset(("待办", "待办事项", "任务", "任务名称", "事项", "事项名称"))
TASK_PREVIEW_LIMIT = 5
_ORDINAL = frozenset(("#", "序号", "编号"))
_MARKER = re.compile(r"^(?:([0-9]{1,3})[.、)）]|[-*+]\s|•)\s*(.*)$")


def parse_markdown(text: str) -> SyntaxTreeNode:
    return SyntaxTreeNode(_MARKDOWN.parse(text))


def _plain_cell(cell):
    children = [c for c in cell.children[0].children if c.type != "text" or c.content]
    if not children:
        return "", False
    if len(children) == 1:
        value = children[0]
        if value.type == "text":
            return value.content, False
        if value.type == "strong" and len(value.children) == 1 and value.children[0].type == "text":
            return value.children[0].content, True
    return None


def table_rows(node):
    """与桌面表格使用同一套解析。复杂单元格继续显示原文，不提供位置操作。"""
    if len(node.children) != 2 or len(node.children[1].children) > 20:
        return None
    rows = []
    for group in node.children:
        for row in group.children:
            if not 2 <= len(row.children) <= 5:
                return None
            cells = [_plain_cell(cell) for cell in row.children]
            if None in cells:
                return None
            rows.append(cells)
    return rows


def _indices(values, labels, *, list_items=False):
    """表格使用完整单元格，列表只接受标题列在开头且边界明确的条目。"""
    order = []
    for value in values:
        matches = []
        for i, title in enumerate(labels):
            if value == title or (
                list_items
                and value.startswith(title)
                and value[len(title) : len(title) + 1] in " （(·：:，,—-\t"
            ):
                matches.append(i)
        if len(matches) != 1 or matches[0] in order:
            return ()
        order.append(matches[0])
    return tuple(order)


def _table_order(node, labels):
    rows = table_rows(node)
    if not rows:
        return ()
    titles = [i for i, (s, _) in enumerate(rows[0]) if s in TASK_COLUMNS]
    if not titles:
        return None
    if len(titles) != 1:
        return ()
    for column, (name, _) in enumerate(rows[0]):
        if name in _ORDINAL and any(row[column][0] != str(i) for i, row in enumerate(rows[1:], 1)):
            return ()
    return _indices((row[titles[0]][0] for row in rows[1:]), labels)


def _list_order(root, answer, labels, *, numbered_only=False, offset=0):
    lines = answer.split("\n")
    values = []
    for node in root.children:
        if node.type in ("ordered_list", "bullet_list"):
            entries = (lines[child.map[0]] for child in node.children)
        elif node.type == "paragraph":
            # 中文顿号与圆点列表会被 CommonMark 解析为普通段落。
            entries = lines[slice(*node.map)]
        else:
            continue
        for line in entries:
            match = _MARKER.match(line.strip())
            if not match or (numbered_only and not match[1]):
                continue
            if match[1] and int(match[1]) != offset + len(values) + 1:
                return ()
            values.append(match[2].replace("**", "").strip())
    return _indices(values, labels, list_items=True) if values else None


def numbered_order(answer: str, labels: tuple[str, ...], *, offset=0) -> tuple[int, ...]:
    return (
        _list_order(parse_markdown(answer), answer, labels, numbered_only=True, offset=offset) or ()
    )


class ViewSnapshot(RootModel[tuple[TaskRef, ...]]):
    """顺序由可核验的展示行决定，写操作还须再次核对版本和范围。"""

    model_config = ConfigDict(frozen=True, strict=True)

    @property
    def items(self) -> tuple[TaskRef, ...]:
        return self.root

    @model_validator(mode="after")
    def validate_items(self):
        if len({key for key, _ in self.items}) != len(self.items) or any(
            key <= 0 or version <= 0 for key, version in self.items
        ):
            raise ValueError("任务引用无效或重复")
        return self

    @classmethod
    def bind_queries(
        cls,
        answer: str,
        batches: list[Iterable[tuple[TaskRef, str]]],
        *,
        preview_limit=0,
    ) -> "ViewSnapshot":
        """同一轮多次查询只提供候选。合并结果没有默认展示顺序。"""
        rows = dict.fromkeys(pair for batch in batches for pair in batch)
        if not rows or len({ref[0] for ref, _ in rows}) != len(rows):
            # 同一任务出现两个版本或两个标题，不能判断用户看到哪一个。
            return cls(())
        refs, labels = zip(*rows, strict=True)
        return cls(refs).bind(
            answer, labels, preview_limit=preview_limit, structured_only=len(batches) > 1
        )

    def bind(
        self, answer: str, labels: tuple[str, ...], *, preview_limit=0, structured_only=False
    ) -> "ViewSnapshot":
        if len(labels) != len(self.items):
            return ViewSnapshot(())
        root = parse_markdown(answer)
        tables = [
            order
            for node in root.children
            if node.type == "table" and (order := _table_order(node, labels)) is not None
        ]
        if tables:
            order = tables[0] if len(tables) == 1 else ()
            listed = _list_order(root, answer, labels)
            if listed and listed != order:
                return ViewSnapshot(())
        else:
            order = _list_order(root, answer, labels)
            if order is None:
                if structured_only:
                    return ViewSnapshot(())
                # 没有结构化清单时，多项结果只绑定客户端实际展示的独立卡片。
                # 空元组则代表匹配有歧义，即使有卡片也不能退回成查询顺序。
                return self if len(self.items) == 1 else ViewSnapshot(self.items[:preview_limit])
        return ViewSnapshot(tuple(self.items[i] for i in order))

    def at(self, position: int) -> TaskRef | None:
        return self.items[position - 1] if 1 <= position <= len(self.items) else None
