"""只提取校方返回的场馆、日期、时间及场地状态。"""

import re
from datetime import date
from decimal import Decimal

from .models import MODES, Activity, Court, Slot, SportsError, clocks


def _val(row, *keys):
    for key in keys:
        value = row.get(key)
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            text = str(value).strip()
            if text and text != "null":
                return text
    return ""


def price(row) -> str | None:
    # 校方未支付记录也会带 TRANAMT=0.00，交易金额为零不能证明场地免费。
    # 有明确报价时优先用报价，无报价时只采信正数交易金额。
    quote = _val(row, "DJ", "JG", "SFBZ", "JE", "FY", "PRICE", "BCJG", "SCJG")
    raw = quote or _val(row, "TRANAMT")
    if raw == "免费":
        return "免费"
    match = re.fullmatch(r"[¥￥]?\s*(\d{1,8}(?:\.\d{1,2}0*)?)\s*元?", raw)
    if not match:
        return None
    amount = Decimal(match[1])
    if not amount:
        return "免费" if quote else None
    return f"¥{amount:.2f}"


def _codes(row, key):
    value = row.get(key)
    if isinstance(value, list):
        return {str(item).strip() for item in value}
    return set(re.findall(r"[\w.-]+", _val(row, key)))


def _rows(raw):
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise SportsError("场馆数据格式异常，暂时无法核实。")
    return raw


def _enabled(row):
    flag = str(row.get("disabled")).strip().lower()
    if flag in {"false", "0", "0.0"}:
        return True
    if flag in {"true", "1", "1.0"}:
        return False
    return None


def catalog(raw) -> tuple[Activity, ...]:
    if not isinstance(raw, dict):
        raise SportsError("无法识别体育场馆目录。")
    sports = _rows(raw.get("xmList"))
    activities = []
    for area in _rows(raw.get("campusList")):
        campus = _val(area, "XQDM_DISPLAY", "XQMC", "NAME").removesuffix("校区")
        campus_code = _val(area, "XQDM")
        if not campus or not campus_code:
            raise SportsError("校区目录缺少名称或编号。")
        for sport in sports:
            areas = _codes(sport, "XQDM")
            if areas and campus_code not in areas:
                continue
            name = _val(sport, "XMMC", "XMDM_DISPLAY", "NAME", "MC")
            code = _val(sport, "XMDM")
            if not name or not code:
                raise SportsError("运动项目缺少名称或编号。")
            modes = _codes(sport, "DCFS") or {"1.0"}
            for mode, value in MODES.items():
                if not modes.intersection({value, value[0]}):
                    continue
                key = "packageVenueList" if mode == "包场" else "dismissalVenueList"
                venues = {}
                for item in _rows(raw.get(key, raw.get("venueList", []))):
                    areas = _codes(item, "SSXQ")
                    projects = _codes(item, "XM")
                    if (areas and campus_code not in areas) or (projects and code not in projects):
                        continue
                    if title := _val(item, "CGMC"):
                        venues[(_val(item, "CGBM"), title)] = None
                activities.append(Activity(campus, name, mode, campus_code, code, tuple(venues)))
    if sports and not activities:
        raise SportsError("无法匹配校区和运动项目，请核对校方目录。")
    return tuple(dict.fromkeys(activities))


def open_dates(raw) -> tuple[date, ...]:
    try:
        if isinstance(raw, list):
            return tuple(sorted({date.fromisoformat(value) for value in raw}))
    except (TypeError, ValueError):
        pass
    raise SportsError("无法识别学校开放的预约日期。")


def time_slots(raw) -> tuple[Slot, ...]:
    results = {}
    for row in _rows(raw):
        try:
            text = "-".join(clocks(_val(row, "CODE")))
        except ValueError:
            raise SportsError("无法识别学校返回的时段。") from None
        state = _enabled(row)
        if text in results and state != results[text].enabled:
            state = None
        results[text] = Slot(text, state)
    return tuple(sorted(results.values(), key=lambda s: s.time))


def _natural(text):
    return tuple((0, int(s)) if s.isdigit() else (1, s) for s in re.split(r"([0-9]+)", text))


def courts(raw, activity: Activity, day: date, time: str) -> tuple[Court, ...]:
    if not isinstance(raw, dict):
        raise SportsError("无法核实场地余量。")
    block = raw.get("datas")
    info = block.get("getOpeningRoom", raw) if isinstance(block, dict) else raw
    if not isinstance(info, dict):
        raise SportsError("无法识别场地列表。")
    names = dict(activity.venues)
    results = {}
    for row in _rows(info.get("rows")):
        for key, expected in (
            ("XQDM", activity.campus_code),
            ("XMDM", activity.sport_code),
            ("YYRQ", day.isoformat()),
            ("YYLX", MODES[activity.mode]),
        ):
            actual = _val(row, key)
            if key == "YYLX" and actual in {"1", "2"}:
                actual += ".0"
            if actual and actual != expected:
                raise SportsError("返回的场地与查询条件不一致，请刷新后重试。")
        if start := _val(row, "KSSJ"):
            try:
                match = "-".join(clocks(start + "-" + _val(row, "JSSJ"))) == time
            except ValueError:
                match = False
            if not match:
                raise SportsError("返回的场地时段不匹配，请刷新后重试。")
        venue = _val(row, "CGMC", "CGBM_DISPLAY") or names.get(_val(row, "CGBM")) or "未标明场馆"
        name = _val(row, "CDMC", "CDH", "CDMC_DISPLAY", "CQMC", "NAME")
        wid = _val(row, "WID")
        if not wid and not name:
            raise SportsError("校方未返回可识别的场地信息。")
        key = (venue, wid or name)
        state = _enabled(row)
        if key in results and state != results[key].available:
            state = None
        results[key] = Court(
            venue,
            name or "未标号场地",
            state,
            price(row),
            wid,
            _val(row, "CGBM"),
            _val(row, "CQBM"),
        )
    return tuple(
        sorted(results.values(), key=lambda c: (c.venue, c.available is not True, _natural(c.name)))
    )
