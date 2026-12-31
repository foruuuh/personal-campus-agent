"""把 LaTeX 公式排成矢量轮廓，在 Qt 文档里和文字一起显示。不联网，也不需要安装 TeX。"""

import logging
import re
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QPainterPath,
    QPainterPathStroker,
    QPyTextObject,
    QTextFormat,
    QTransform,
)

from app.desktop.theme import CHAT_FONT_PX, COLORS

_LOG = logging.getLogger(__name__)

OBJECT = QTextFormat.ObjectTypes.UserObject + 1
SOURCE = QTextFormat.Property.UserProperty + 1
DISPLAY = QTextFormat.Property.UserProperty + 2

# 数学字体的小写字母偏矮，略微放大才能与正文等高。
_SCALE = 1.15
# 数学字体没有汉字，先用等宽的方块占位，画的时候再换成界面字体。
_STAND_IN = "▢"
_CHINESE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
_UNKNOWN = re.compile(r">\s*\\[A-Za-z]")
_ENTITY = re.compile(r"&#(\d+);")
_STEP = re.compile(r"([MLQCZ])([^MLQCZ]*)")


@dataclass(frozen=True)
class Drawing:
    """坐标以基线左端为原点，ascent 和 descent 都是正数。"""

    path: QPainterPath
    chinese: tuple[tuple[str, QPointF, float], ...]
    width: float
    ascent: float
    descent: float


@lru_cache(maxsize=256)
def typeset(source, display=False, size=CHAT_FONT_PX):
    """无法识别的写法返回 None，由调用方显示原文。"""
    if not source.strip() or len(source) > 2000:
        return None
    try:
        import ziamath

        options = {"size": size * _SCALE}
        math = ziamath.Latex(source, inline=not display, **options)
        markup = math.mathmlstr()
        if _UNKNOWN.search(markup):
            return None
        # 汉字以数字编号的形式出现，先还原。< 和 & 等保留字符不能动。
        markup = _ENTITY.sub(
            lambda hit: chr(int(hit[1])) if _CHINESE.match(chr(int(hit[1]))) else hit[0], markup
        )
        words = _CHINESE.findall(markup)
        if words:
            # 上下标在 MathML 里会重新排序，按它的顺序替换才能对上位置。
            math = ziamath.Math(_CHINESE.sub(_STAND_IN, markup), **options)
        svg = math.svgxml()
    except Exception:
        # 模型可能写出任何内容，第三方解析器抛出的异常类型不固定。
        return None
    try:
        return _outline(svg, words)
    except (ArithmeticError, LookupError, TypeError, ValueError):
        _LOG.warning("公式轮廓转换失败", exc_info=True)
        return None


@lru_cache(maxsize=1)
def _stand_in():
    import ziamath

    return next(ziamath.Latex(_STAND_IN).svgxml().iter("symbol")).get("id")


def _numbers(text):
    return [float(n) for n in text.replace(",", " ").split()]


def _shape(data):
    path = QPainterPath()
    for step, values in _STEP.findall(data):
        points = _numbers(values)
        points = [QPointF(*points[i : i + 2]) for i in range(0, len(points), 2)]
        if step == "M":
            path.moveTo(*points)
        elif step == "L":
            path.lineTo(*points)
        elif step == "Q":
            path.quadTo(*points)
        elif step == "C":
            path.cubicTo(*points)
        else:
            path.closeSubpath()
    return path


def _outline(svg, words):
    left, top, width, height = _numbers(svg.get("viewBox"))
    symbols = {}
    inside = set()
    for symbol in svg.iter("symbol"):
        shape = QPainterPath()
        for part in symbol.iter("path"):
            shape.addPath(_shape(part.get("d")))
            inside.add(part)
        symbols[symbol.get("id")] = shape, _numbers(symbol.get("viewBox"))
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.WindingFill)
    chinese = []
    remaining = iter(words)
    blank = _stand_in() if words else None
    for node in svg.iter():
        if node.tag == "use":
            name = node.get("href")[1:]
            shape, (box_x, box_y, box_width, _) = symbols[name]
            if not box_width:
                continue  # 空格
            x, y = float(node.get("x")), float(node.get("y"))
            scale = float(node.get("width")) / box_width
            origin = QPointF(x - left - box_x * scale, y - box_y * scale)
            if name == blank:
                area = shape.boundingRect()
                center = origin + QPointF(area.center().x() * scale, 0)
                # 字形按每字 12 个单位存放，乘以比例就是实际字号。
                if (word := next(remaining, None)) is None:
                    return None
                chinese.append((word, center, 12 * scale / _SCALE))
                continue
            place = QTransform.fromTranslate(origin.x(), origin.y()).scale(scale, scale)
            path.addPath(place.map(shape))
        elif node.tag == "rect" or (node.tag == "path" and node not in inside):
            line = QPainterPath()
            if node.tag == "rect":
                x, y, w, h = (float(node.get(k)) for k in ("x", "y", "width", "height"))
                line.addRect(QRectF(x, y, w, h))
            else:
                line = _shape(node.get("d"))
            if node.get("stroke"):
                pen = QPainterPathStroker()
                pen.setWidth(float(node.get("stroke-width", 1)))
                line = pen.createStroke(line)
            path.addPath(line.translated(-left, 0))
    if next(remaining, None) is not None:
        return None
    return Drawing(path, tuple(chinese), width, -top, height + top)


class FormulaObject(QPyTextObject):
    """在文字行内绘制公式。绘制时才取颜色，切换主题不用重排。"""

    def _measure(self, doc, style):
        size = style.intProperty(QTextFormat.Property.FontPixelSize) or CHAT_FONT_PX
        drawing = typeset(style.property(SOURCE), bool(style.property(DISPLAY)), size)
        # 超出对话宽度时等比缩小，不截断。
        room = doc.textWidth() - 48
        scale = min(1.0, room / drawing.width) if room > 0 else 1.0
        return drawing, scale

    def intrinsicSize(self, doc, position, style):
        drawing, scale = self._measure(doc, style)
        style = style.toCharFormat()
        # Qt 按小写字母的半高居中，补齐较短的一侧，公式的基线才会落在文字基线上。
        middle = QFontMetrics(style.font()).xHeight() / 2
        half = max(drawing.ascent * scale - middle, drawing.descent * scale + middle)
        return QSizeF(drawing.width * scale, 2 * half)

    def drawObject(self, painter, rect, doc, position, style):
        drawing, scale = self._measure(doc, style)
        middle = QFontMetrics(style.toCharFormat().font()).xHeight() / 2
        color = QColor(COLORS["ink"])
        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        painter.translate(rect.left(), rect.center().y() + middle)
        painter.scale(scale, scale)
        painter.fillPath(drawing.path, color)
        painter.setPen(color)
        for word, point, size in drawing.chinese:
            font = QFont(doc.defaultFont())
            font.setPixelSize(max(1, round(size)))
            painter.setFont(font)
            width = QFontMetricsF(font).horizontalAdvance(word)
            painter.drawText(point - QPointF(width / 2, 0), word)
        painter.restore()
