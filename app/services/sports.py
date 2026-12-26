"""桌面和 Agent 共用只读场馆服务。按用户选定的日期和时间范围查余量。"""

from concurrent.futures import TimeoutError
from dataclasses import replace
from time import monotonic
from threading import Event

from app.campus.identity import CampusAuthError, CampusSystem
from app.campus.szu.sports.models import Schedule, SportsError, SportsQuery, VenueSearch, clocks
from app.services.auth import AuthKind, CampusAuthService
from app.services.contracts import StorageError


def _open(cancelled):
    try:
        from app.campus.szu.sports.client import open_client
    except ImportError:
        raise CampusAuthError("请安装桌面端依赖后使用体育场馆。") from None
    return open_client(cancelled)


def query_schedule(
    client, query: SportsQuery, *, refresh=False, cancelled=None, start_time=None
) -> Schedule:
    def check():
        if cancelled is not None and cancelled.is_set():
            raise SportsError("已取消后续场馆查询。")

    check()
    catalog, dates = client.directory(refresh=refresh)
    result = Schedule(catalog, dates, query)
    matches = [entry for entry in catalog if entry.matches(query)]
    if not matches:
        return replace(result, message="校方目录中没有匹配的校区、项目或预约方式，请参考可选目录。")
    if not query.day:
        return replace(
            result, message="请选择开放日期后查看当天时段。" if dates else "校方暂未列出开放日期。"
        )
    if query.day not in dates:
        return replace(result, message=f"{query.day} 不在校方当前开放的预约日期内。")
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
    if start_time:
        # 由学校时段确定结束时间，不能假设每场都是一小时。
        choices = [
            s.time
            for s in slots
            if s.enabled is True
            and clocks(s.time)[0] == start_time.zfill(5)
            and (not query.time_range or s.time == query.time_range)
        ]
        if len(choices) != 1:
            raise SportsError("无法匹配唯一的可选开始时刻，请查询当天时段并指定完整时间。")
        query = query.model_copy(update={"time_range": choices[0]})
    sample = isinstance(query, VenueSearch) and query.first_available
    message = ""
    if not slots:
        message = "学校未列出这一天的时段。"
    elif query.time_range or sample:
        bounds = clocks(query.time_range) if query.time_range else None
        earliest = (
            result.checked_at.strftime("%H:%M")
            if sample and not bounds and query.day == result.checked_at.date()
            else None
        )
        remaining = set(activity.names)
        results = list(slots)
        for index, slot in enumerate(slots):
            left, right = clocks(slot.time)
            if slot.enabled is not True or (earliest and left < earliest):
                continue
            if bounds and not (bounds[0] <= left and right <= bounds[1]):
                continue
            check()
            courts = client.courts(activity, query.day, slot.time)
            results[index] = replace(slot, courts=courts)
            if sample:
                available = {court.venue for court in courts if court.available is True}
                remaining.difference_update(available)
                if available and not remaining:
                    break
        slots = tuple(results)
        if all(slot.courts is None for slot in slots):
            message = "指定范围内没有完整且可选的时段，未查询场地。"
    return Schedule(catalog, dates, query, slots, message)


class SportsService:
    def __init__(self, auth: CampusAuthService, sessions, owner):
        self._auth = auth
        self._session = auth.register(CampusSystem.SPORTS, _open, recoverable=(SportsError,))
        from app.services.bookings import BookingService

        self.bookings = BookingService(self._session, sessions, owner)
        self.listener = None
        self._session.listener = self._event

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
        self._session.stop(clear_session=clear_session)

    def needs_login(self):
        return self._session.needs_credentials(self.status().remembered)

    def submit(
        self,
        query: SportsQuery,
        *,
        credentials=None,
        interactive=False,
        refresh=False,
        cancelled=None,
    ):
        return self._session.request(
            lambda client: query_schedule(client, query, refresh=refresh, cancelled=cancelled),
            interactive=interactive,
            credentials=credentials,
            read_only=True,
        )

    def lookup(self, query, check):
        """聊天查询不弹出登录框。缺少凭据或需要验证码时，交给桌面窗口。"""
        check()
        try:
            login = not self._session.ready and (
                self._session.paused or not self.status().remembered
            )
        except StorageError:
            raise SportsError("暂时无法读取校园账号状态。") from None
        if login:
            raise SportsError(
                "请先在桌面侧栏「体育场馆」登录并完成校方验证，无需在聊天中提供账号密码。"
            )
        cancelled = Event()
        future = self.submit(query, cancelled=cancelled)
        if future is None:
            raise SportsError("校园账号或体育场馆正在处理其他请求，请稍后重试。")
        try:
            return self._wait(future, check)
        finally:
            cancelled.set()

    @staticmethod
    def _wait(future, check):
        deadline = monotonic() + 90
        while True:
            check()
            try:
                return future.result(timeout=0.2)
            except TimeoutError:
                if future.done() or monotonic() >= deadline:
                    raise SportsError("本次查询超时，未能核实场地余量。") from None
            except CampusAuthError:
                raise SportsError(
                    "场馆登录未完成，请前往桌面侧栏「体育场馆」检查登录和验证码。"
                ) from None
            except SportsError:
                raise
            except Exception:
                raise SportsError("体育场馆查询失败，暂时无法核实余量。") from None
