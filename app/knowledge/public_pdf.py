"""公开 PDF。只解析核对过版式的附件，换版后需重新核对页码、图中文字与适用人群。"""

import re
from bisect import bisect_right
from hashlib import sha256
from io import BytesIO
from itertools import accumulate

from app.knowledge.catalog import Document, Guide

MAX_PDF_BYTES = 10_000_000

# 45 页的同名标准缺少竞赛目录。精确绑定已核原件，也避免将手工核对的内容套到新版。
_REVIEWED = {
    "S088": ("6cef6a90109adb9ecde3a8ece1a0f6007a7828b87414ca4896e32fca844f60f6", 47),
    "S133": ("4b3170b017326e4d3d93c85e5f16e53bf52027ef57da92c4e9b6909555a752ec", 11),
}


def _chunks(scope: str, pages: dict[int, str]):
    """先拼接同一节内跨页的句子，再从字偏移还原每段实际引用的页码。"""
    numbers = list(pages)
    offsets = list(accumulate(map(len, pages.values())))
    text = "".join(pages.values())
    start = 0
    while start < len(text):
        end = min(len(text), start + 330)
        if end < len(text):
            # 优先整句或列表的完整分项，再考虑逗号。
            for delimiters in ("。！？；\n", "，"):
                cut = max(text.rfind(mark, start + 100, end) for mark in delimiters)
                if cut != -1:
                    end = cut + 1
                    break
        first = numbers[bisect_right(offsets, start)]
        last = numbers[bisect_right(offsets, end - 1)]
        span = str(first) if first == last else f"{first}–{last}"
        body = text[start:end].strip()
        if body:
            yield f"{scope} · 第 {span} 页\n{body}"
        start = end


def _degree(pages: dict[int, str]):
    # 41、42 页在页中切换专业。同一附件里，署名单位与成果认定门槛并不通用。
    engineering, big_data = _split_at(pages[41], "申请大数据技术与工程硕士学位创新成果的要求")
    data_end, computing = _split_at(pages[42], "申请计算机技术、软件工程硕士学位创新成果的要求")
    for label, start, end in (
        ("专业概况", 1, 4),
        ("博士学位授予标准", 5, 25),
        ("硕士学位授予标准", 26, 37),
        ("其他规定及生效年级", 38, 38),
    ):
        # 第 39 页为编写人员名单。
        yield from _chunks(_degree_label(label), {i: pages[i] for i in range(start, end + 1)})
    for label, group in (
        ("电子与信息工程学院硕士研究成果", {40: pages[40], 41: engineering}),
        ("大数据技术与工程硕士创新成果", {41: big_data, 42: data_end}),
        (
            "计算机技术、软件工程硕士创新成果",
            {42: computing, **{i: pages[i] for i in (43, 44, 45)}},
        ),
        ("电子与信息工程学院研究生高水平学科竞赛目录", {46: pages[46], 47: pages[47]}),
    ):
        yield from _chunks(_degree_label(label), group)


def _degree_label(label: str) -> str:
    return f"0854 电子信息（2025 级起）· {label}"


def _split_at(text: str, marker: str) -> tuple[str, str]:
    before, match, after = text.partition(marker)
    if not match:
        raise ValueError("未识别 PDF 章节边界")
    return before, match + after


def _housing(pages: dict[int, str]):
    # 手册中的部分醒目文字在图层中，按原件逐页补录。排除截屏示例及不完整的按钮标签。
    login, apply = _split_at(pages[1], "单个办理")
    login = login.partition("二、办理流程")[0].replace("可扫描", "手机或外部网环境：可扫描")
    yield from _chunks("学生住宿管理系统登录", {1: login})
    yield from _chunks("住宿申请与入住", {1: apply, 3: pages[3], 4: pages[4], 5: pages[5]})
    yield from _chunks("调宿申请与搬迁", {6: pages[6] + "\n", 8: pages[8]})
    _, checkout = _split_at(pages[9], "单个办理")
    before, office = _split_at(pages[11], "至财务处")
    materials = (
        "请务必打印退费证明！！！，并到银行打印含有住宿费缴纳情况的银行流水信息，"
        "携退宿证明、银行流水"
    )
    yield from _chunks("退宿申请与退费", {9: checkout, 11: before + materials + office})


def parse_pdf(guide: Guide, data: bytes) -> Document:
    expected = _REVIEWED.get(guide.code)
    if not expected or len(data) > MAX_PDF_BYTES or sha256(data).hexdigest() != expected[0]:
        raise ValueError("未核验的 PDF 或附件版本已变更")
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as exc:
        raise ValueError("更新 PDF 需安装 szu 可选依赖") from exc
    try:
        with PdfReader(BytesIO(data), strict=True) as reader:
            if reader.is_encrypted or len(reader.pages) != expected[1]:
                raise ValueError("附件加密或页数不匹配")
            pages = {}
            for i, page in enumerate(reader.pages, 1):
                text = page.extract_text().strip()
                # Word 导出的正文存在硬换行，保留段落及竞赛目录的分项边界。
                text = re.sub(r"(?<![。；！？ ])\n(?!\d+．)", "", text)
                text = re.sub(r" +\n", "\n", text)
                pages[i] = re.sub(r"[ \t]+", " ", text)
    except PyPdfError as exc:
        raise ValueError("公开 PDF 解析失败") from exc
    if any(not t and (guide.code, i) not in {("S133", 7), ("S133", 10)} for i, t in pages.items()):
        raise ValueError("公开 PDF 缺失文本层")
    sections = tuple(_degree(pages) if guide.code == "S088" else _housing(pages))
    return Document(guide.code, guide.updated, sections)
