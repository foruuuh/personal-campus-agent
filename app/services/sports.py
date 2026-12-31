"""桌面和 Agent 共用只读场馆服务。按用户选定的日期和时间范围查余量。"""

from concurrent.futures import TimeoutError
from dataclasses import replace
from time import monotonic
from threading import Event

from app.campus.identity import CampusAuthError, CampusSystem, SessionExpired
from app.services.access import request_access
from app.campus.szu.sports.models import Schedule, SportsError, SportsQuery, VenueSearch, clocks
from app.services.auth import AuthKind, CampusAuthService
from app.services.contracts import StorageError
from app.services.records import storage


def _open(cancelled):
    try:
        from app.campus.szu.sports.client import open_client
    except ImportError:
        raise CampusAuthError("请安装桌面端依赖后使用体育场馆。") from None
    return open_client(cancelled)


def query_schedule(
    client, query: SportsQuery, *, refresh=False, cancelled=None, start_time=None
) -> Schedule:
    from app.campus.szu.sports.models import CHINA

    def check():
        if cancelled is not None and cancelled.is_set():
            raise SportsError("已取消后续场馆查询。")

    check()
    catalog, dates = client.directory(refresh=refresh)
    result = Schedule(catalog, dates, query)
    now = result.checked_at.astimezone(CHINA)
    result = replace(result, checked_at=now)
    if not dates:
        return replace(
            result, availability="unknown", message="校方未返回开放日期，暂时无法核实可预约情况。"
        )
    if query.day and query.day not in dates:
        return result.unavailable("该日期不在校方当前开放的预约日期内。")
    matches = [entry for entry in catalog if entry.matches(query)]
    if not matches:
        return replace(result, message="校方目录中没有匹配的校区、项目或预约方式，请参考可选目录。")
    if not query.day:
        return replace(result, message="请选择开放日期后查看当天时段。")
    if not query.campus or not query.sport:
        return replace(result, message="请选择校区和运动项目后查询时段。")
    if not query.mode and any(entry.mode == "包场" for entry in matches):
        matches = [entry for entry in matches if entry.mode == "包场"]
    if len(matches) != 1:
        return replace(result, message="校方目录存在多个匹配项，无法唯一确定场馆项目。")
    activity = matches[0]
    query = query.model_copy(update={"mode": activity.mode})
    check()
    slots = client.times(activity, query.day)
    current = now.strftime("%H:%M") if query.day == now.date() else None

    def at_query_time(slot):
        start, end = clocks(slot.time)
        if current is None or start > current:
            return slot
        return replace(slot, elapsed=True, ended=end <= current)

    try:
        slots = tuple(at_query_time(s) for s in slots)
    except ValueError:
        raise SportsError("无法识别学校返回的时段。") from None
    if start_time and slots:
        # 由学校时段确定结束时间，不能假设每场都是一小时。
        # 不可选的场次也保留，用同一份时段表解释「已结束」或「不可选」。
        choices = [
            s.time
            for s in slots
            if clocks(s.time)[0] == start_time.zfill(5)
            and (not query.time_range or s.time == query.time_range)
        ]
        if not choices:
            return replace(result, query=query).unavailable(
                f"校方时段表中没有与 {start_time.zfill(5)} 开场要求匹配的场次。"
            )
        if len(choices) > 1:
            raise SportsError("有多个场次在同一时刻开始，请指定完整时段。")
        query = query.model_copy(update={"time_range": choices[0]})
    sample = isinstance(query, VenueSearch) and query.first_available
    result = replace(result, query=query, slots=slots)
    if query.time_range or sample:
        remaining = set(activity.names)
        checked = {}
        for slot in result.scoped_slots:
            if slot.enabled is not True or slot.elapsed:
                continue
            check()
            courts = client.courts(activity, query.day, slot.time)
            checked[slot.time] = replace(slot, courts=courts)
            if sample:
                available = {court.venue for court in courts if court.available is True}
                remaining.difference_update(available)
                if available and not remaining:
                    break
        result = replace(result, slots=tuple(checked.get(s.time, s) for s in slots))
    return result.assess()


class SportsService:
    def __init__(self, auth: CampusAuthService, sessions, owner):
        self._auth = auth
        self._session = auth.channel(CampusSystem.SPORTS, _open, recoverable=(SportsError,))
        from app.services.bookings import BookingService

        self.bookings = BookingService(self._session, sessions, owner)
        self.listener = None
        self._session.listener = self._event
        self._closed = False

    def retire(self):
        self.listener = None
        self._closed = True
        self.bookings.retire()

    def status(self):
        return self._auth.status(CampusSystem.SPORTS)

    def _event(self, event):
        if self.listener:
            self.listener(event)
        elif event.kind == AuthKind.VERIFY:
            self.respond(event.request_id, None)

    def respond(self, request_id, code):
        return self._session.respond(request_id, code)

    def stop(self, *, clear_session=True):
        if not self._closed:
            self._session.stop(clear_session=clear_session)

    @storage
    def needs_login(self):
        return self._session.needs_credentials()

    def submit(
        self,
        query: SportsQuery,
        *,
        interactive=False,
        refresh=False,
        cancelled=None,
    ):
        if self._closed:
            return None
        return self._session.request(
            lambda client: query_schedule(client, query, refresh=refresh, cancelled=cancelled),
            interactive=interactive,
            read_only=True,
            resume_read=True,
        )

    def lookup(self, query, check):
        """聊天查询不弹出登录框。缺少凭据或需要验证码时，交给桌面窗口。"""
        check()
        try:
            status = self.status()
            login = not status.connected and (
                not status.label or not status.recoverable or status.paused
            )
        except StorageError:
            raise SportsError("暂时无法读取校园账号状态。") from None
        if login:
            request_access(CampusSystem.SPORTS)
            if status.recoverable:
                raise SportsError("体育场馆连接已暂停，可以手动恢复会话。")
            raise SportsError(
                "体育场馆需要连接校园账号，请使用本机账号入口，无需在聊天中提供账号密码。"
            )
        cancelled = Event()
        future = self.submit(query, cancelled=cancelled)
        if future is None:
            raise SportsError("校园账号或体育场馆正在处理其他请求，请稍后重试。")
        try:
            return self._wait(future, check)
        finally:
            cancelled.set()

    def _wait(self, future, check):
        deadline = monotonic() + 90
        while True:
            check()
            try:
                return future.result(timeout=0.2)
            except TimeoutError:
                if future.done() or monotonic() >= deadline:
                    raise SportsError("本次查询超时，未能核实场地余量。") from None
            except SessionExpired:
                request_access(CampusSystem.SPORTS)
                raise SportsError("体育场馆需要重新连接校园账号。") from None
            except CampusAuthError:
                if self._session.paused:
                    request_access(CampusSystem.SPORTS)
                raise SportsError("体育场馆暂时无法连接，请稍后重试。") from None
            except SportsError:
                raise
            except Exception:
                raise SportsError("体育场馆查询失败，暂时无法核实余量。") from None
