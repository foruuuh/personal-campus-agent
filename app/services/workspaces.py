"""将已核验的校园身份映射到独立的本地 owner，保留旧记录的主键与关联。"""

from hashlib import sha256
from secrets import randbits
from typing import NamedTuple
from uuid import uuid4

from sqlalchemy import or_, select, union_all
from sqlalchemy.dialects.sqlite import insert

from app.campus.identity import CampusAuthError
from app.db.models import Base, CampusWorkspace, CampusWorkspaceAlias, User, WorkspaceDevice


def account_digest(salt: str, account: str) -> str:
    """摘要仅用于本机匹配，不作为认证依据。"""
    return sha256(f"{salt}\0{account.strip()}".encode()).hexdigest()


def _portal_digest(salt: str, uid: str) -> str:
    return sha256(f"ehall\0{salt}\0{uid.strip()}".encode()).hexdigest()


class _Binding(NamedTuple):
    workspace: CampusWorkspace | None = None
    match: bool | None = None
    alias_target: int | None = None


def _lookup(db, device: WorkspaceDevice, account: str, uid: str | None) -> _Binding:
    """登录名、别名与办事大厅标识必须指向同一个工作区。仅 UID 匹配不能自动登录。"""
    identifiers = (account, uid) if uid is not None else (account,)
    accounts = [account_digest(device.salt, value) for value in identifiers]
    portals = [_portal_digest(device.salt, value) for value in identifiers]
    aliases = {
        alias.account_key: alias.owner_id
        for alias in db.scalars(
            select(CampusWorkspaceAlias).where(
                CampusWorkspaceAlias.device == device.device,
                CampusWorkspaceAlias.account_key.in_(accounts),
            )
        )
    }
    rows = db.scalars(
        select(CampusWorkspace).where(
            CampusWorkspace.device == device.device,
            or_(
                CampusWorkspace.account_key.in_(accounts),
                CampusWorkspace.portal_key.in_(portals),
                CampusWorkspace.owner_id.in_(aliases.values()),
            ),
        )
    ).all()
    if len(rows) > 1:
        return _Binding(match=False)
    if not rows:
        return _Binding()
    row = rows[0]
    if row.account_key != accounts[0] and aliases.get(accounts[0]) != row.owner_id:
        target = row.owner_id if uid is not None and row.portal_key == portals[1] else None
        return _Binding(match=False, alias_target=target)
    if uid is None or row.portal_key is None:
        return _Binding(row)
    return _Binding(row, row.portal_key == portals[1])


def mask_account(account: str) -> str:
    if len(account) < 6:
        return "****"
    return f"{account[:2]}****{account[-2:]}"


def _owner_used(db, owner: int, *, include_mapping: bool = True) -> bool:
    # 旧库允许先有会话、待办、公文而没有 users 记录。
    columns = [User.id, WorkspaceDevice.device, WorkspaceDevice.guest_owner]
    mappings = {CampusWorkspace.__table__, CampusWorkspaceAlias.__table__}
    columns.extend(
        t.c.owner_id
        for t in Base.metadata.tables.values()
        if "owner_id" in t.c and (include_mapping or t not in mappings)
    )
    used = union_all(*(select(c).where(c == owner) for c in columns)).limit(1)
    return db.scalar(used) is not None


def _new_owner(db) -> int:
    owner = randbits(52)
    while not owner or _owner_used(db, owner):
        owner = randbits(52)
    return owner


class WorkspaceStore:
    def __init__(self, sessions, device: int = 1):
        self._sessions = sessions
        self.device = device
        with sessions() as db:
            if db.get(WorkspaceDevice, device) is not None:
                return
        with sessions.begin() as db:
            self._register(db)

    def _register(self, db):
        db.execute(
            insert(WorkspaceDevice)
            .values(
                device=self.device,
                salt=uuid4().hex,
                guest_owner=self.device,
                legacy_pending=False,
            )
            .on_conflict_do_nothing()
        )
        device = db.get(WorkspaceDevice, self.device)
        # 新设备编号也可能碰巧是另一设备的账号或游客编号。
        if device.guest_owner == self.device and (
            db.get(CampusWorkspace, self.device)
            or db.scalar(
                select(WorkspaceDevice).where(
                    WorkspaceDevice.device != self.device,
                    WorkspaceDevice.guest_owner == self.device,
                )
            )
        ):
            device.guest_owner = _new_owner(db)
        return device

    def guest(self) -> int:
        with self._sessions() as db:
            return db.get(WorkspaceDevice, self.device).guest_owner

    def current(self) -> int:
        """只恢复明确选择持久化的工作区。单次登录下次启动回到游客。"""
        with self._sessions() as db:
            device = db.get(WorkspaceDevice, self.device)
            if device.active_owner is not None:
                row = db.get(CampusWorkspace, device.active_owner)
                if row and row.device == self.device:
                    return row.owner_id
            return device.guest_owner

    def portal_matches(self, account: str, uid: str) -> bool | None:
        """只读校验。True 表示同一绑定，False 表示冲突，None 表示尚未绑定。"""
        if not account.strip() or not uid.strip():
            return False
        with self._sessions() as db:
            device = db.get(WorkspaceDevice, self.device)
            return _lookup(db, device, account, uid).match

    def portal_alias_target(self, account: str, uid: str) -> int | None:
        """新登录名可经本人确认后归入的工作区。绝不合并既有工作区。"""
        if not account.strip() or not uid.strip():
            return None
        with self._sessions() as db:
            device = db.get(WorkspaceDevice, self.device)
            return _lookup(db, device, account, uid).alias_target

    def owner_for(
        self, account: str, *, portal_uid: str | None = None, alias_target: int | None = None
    ) -> int:
        """仅在认证成功后分配。分配和激活分开，后续失败不会切换工作区。"""
        account = account.strip()
        if not account:
            raise ValueError("校园账号不能为空。")
        if portal_uid is not None and not portal_uid.strip():
            raise CampusAuthError("办事大厅未返回有效身份，未绑定工作区。")
        with self._sessions.begin() as db:
            # 先取得 SQLite 写锁，使两个同时完成验证的站点使用同一映射。
            device = self._register(db)
            row, match, target = _lookup(db, device, account, portal_uid)
            if alias_target is not None:
                if target is None or target != alias_target:
                    raise CampusAuthError("无法核对登录名与工作区的关联，未更改绑定。")
                db.add(
                    CampusWorkspaceAlias(
                        device=self.device,
                        account_key=account_digest(device.salt, account),
                        owner_id=target,
                    )
                )
                return target
            if match is False:
                raise CampusAuthError("校园身份与已有工作区冲突，未更改绑定。")
            if row is None:
                row = CampusWorkspace(
                    owner_id=_new_owner(db),
                    device=self.device,
                    account_key=account_digest(device.salt, account),
                    mask=mask_account(account),
                )
                db.add(row)
            if portal_uid is not None and row.portal_key is None:
                row.portal_key = _portal_digest(device.salt, portal_uid)
            return row.owner_id

    def label(self, owner: int) -> str:
        with self._sessions() as db:
            row = db.get(CampusWorkspace, owner)
            return row.mask if row and row.device == self.device else ""

    def matches(self, owner: int, account: str) -> bool:
        with self._sessions() as db:
            device = db.get(WorkspaceDevice, self.device)
            row = _lookup(db, device, account, None).workspace
            return row is not None and row.owner_id == owner

    def activate(self, owner: int, *, persist: bool):
        with self._sessions.begin() as db:
            row = db.get(CampusWorkspace, owner)
            if row is None or row.device != self.device:
                raise ValueError("该工作区不属于当前设备。")
            device = db.get(WorkspaceDevice, self.device)
            device.active_owner = owner if persist else None
            if device.legacy_pending and device.legacy_candidate is None:
                device.legacy_candidate = owner

    def legacy_pending(self, owner: int) -> bool:
        with self._sessions() as db:
            device = db.get(WorkspaceDevice, self.device)
            return bool(device and device.legacy_pending and device.legacy_candidate == owner)

    def resolve_legacy(self, owner: int, *, accept: bool) -> int:
        """只允许首个激活的账号认领。拒绝则保留旧记录，不向游客或后续账号开放。"""
        with self._sessions.begin() as db:
            device = db.get(WorkspaceDevice, self.device)
            row = db.get(CampusWorkspace, owner)
            if row is None or row.device != self.device:
                raise ValueError("该工作区不属于当前设备。")
            if not device.legacy_pending or device.legacy_candidate != owner:
                return owner
            if accept:
                # 必须在新账号开始写入数据前完成，避免两个已有工作区意外合并。
                if _owner_used(db, owner, include_mapping=False):
                    raise ValueError("当前工作区已有内容，未覆盖本机数据。")
                row.owner_id = self.device
                if device.active_owner == owner:
                    device.active_owner = self.device
            device.legacy_pending = False
            device.legacy_candidate = None
            return row.owner_id

    def logout(self):
        with self._sessions.begin() as db:
            device = db.get(WorkspaceDevice, self.device)
            if device:
                device.active_owner = None
