"""记忆的输入和内容结构。这里只描述数据，不调用模型、不授权、不读写 SQLite。"""

from dataclasses import field
from datetime import date
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic.dataclasses import dataclass

from app.db.models import EducationLevel
from app.memory.dates import parse_day

IntentKind = Literal["facts", "mixed", "material", "blocked", "none"]
MemoryKind = Literal["profile", "preferences"]
ProfileField = Literal[
    "name", "university", "college", "major", "education_level", "grade", "research_direction"
]
PreferenceField = Literal["study_end", "focus_minutes", "break_minutes"]
MemoryField = Literal[ProfileField, PreferenceField]
MemoryAction = Literal["ADD", "UPDATE", "IGNORE", "ASK"]


class MemorySchema(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


def _printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("资料不能含有控制字符或换行")
    return value


ProfileText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
    AfterValidator(_printable),
]


class ProfileMemory(MemorySchema):
    """本次提及的个人资料。没有提到的字段不参与更新。"""

    name: ProfileText | None = None
    university: ProfileText | None = None
    college: ProfileText | None = None
    major: ProfileText | None = None
    education_level: EducationLevel | None = Field(
        default=None,
        description="本科 undergraduate，硕士 master，博士 phd，未区分硕博的研究生 graduate",
    )
    grade: int | None = Field(default=None, ge=1, le=2**63 - 1)
    research_direction: ProfileText | None = None

    @field_validator("education_level", mode="before")
    @classmethod
    def parse_level(cls, value: object) -> object:
        # 允许模型 JSON 和 Python 字典使用同一组学历代码，其余字段保持严格类型。
        return EducationLevel(value) if isinstance(value, str) else value


class StudyPreferences(MemorySchema):
    """学习时长以整数分钟表示。0 分钟休息是有效设置。"""

    study_end: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    focus_minutes: int | None = Field(default=None, ge=1, le=240)
    break_minutes: int | None = Field(default=None, ge=0, le=240)


PROFILE_FIELDS = frozenset(ProfileMemory.model_fields)
PREFERENCES = frozenset(StudyPreferences.model_fields)


DayScope = Annotated[str, Field(pattern=r"^(今天|明天|[0-9]{4}-[0-9]{2}-[0-9]{2})$")]


class PreferenceScope(MemorySchema):
    scope: Literal["长期"] | DayScope = Field(description="长期、今天、明天或 YYYY-MM-DD")

    def resolve(self, today: date) -> date | None:
        return None if self.scope == "长期" else parse_day(self.scope, today)


class RecallRequest(PreferenceScope):
    """只读字段建议。由调用方另行检查授权，模型不能指定用户、会话或权限。"""

    profile: list[ProfileField] = Field(default_factory=list, max_length=len(PROFILE_FIELDS))
    preferences: list[PreferenceField] = Field(default_factory=list, max_length=len(PREFERENCES))
    scope: Literal["长期"] | DayScope = "长期"
    profile_only: bool = False


class Candidate(MemorySchema):
    """模型对一段原话的解释。should_save 是建议，不能代替用户的确认。"""

    subject: Literal["self", "other", "unknown"]
    certainty: Literal["confirmed", "tentative", "unknown"]
    duration: Literal["long_term", "temporary", "unknown"]
    should_save: bool
    evidence: str = Field(min_length=1, max_length=512)
    # 同一段含有多个时长时，用更短的逐字段引文区分数值。
    value_evidence: dict[MemoryField, ProfileText] = Field(default_factory=dict)
    values: dict[MemoryField, int | str] = Field(
        min_length=1, max_length=len(PROFILE_FIELDS | PREFERENCES)
    )


class FieldDecision(MemorySchema):
    """同一项事实的两种条件决策。相同值总是忽略，旧值留在本机。"""

    missing: Literal["ADD", "IGNORE", "ASK"]
    different: Literal["UPDATE", "IGNORE", "ASK"]
    change_evidence: str | None = Field(default=None, max_length=512, repr=False)

    def grounded(self, evidence: str, value: int | str) -> "FieldDecision":
        """核实更正引文的来源。缺失时只收窄覆盖分支，不妨碍首次新增。"""
        if self.different != "UPDATE":
            return self
        quote = "".join((self.change_evidence or "").split())
        if (
            any(c.isalnum() for c in quote)
            and quote != "".join(str(value).split())
            and quote in "".join(evidence.split())
        ):
            return self
        return self.model_copy(update={"different": "ASK", "change_evidence": None})


Scene = Literal["coding", "architecture", "study", "writing", "planning", "general"]
Dimension = Literal["preference", "interest", "skill", "goal", "habit"]


class Observation(MemorySchema):
    category: Dimension
    evidence: str = Field(min_length=2, max_length=240)
    value: str = Field(min_length=1, max_length=120)
    basis: Literal["request", "explicit", "correction", "exception"]
    subject: Literal["self", "other", "uncertain"]
    scope: Literal["global", "topic"] = "global"
    # 语义模型判断这次行为与同场景、同值的独立观察能否共同支持默认值。
    repeatable: bool = False
    # 缺省需确认。仅稳定、低敏、本人自述的兴趣或技能可提议自动积累。
    low_risk: bool = False


class RecordSignal(MemorySchema):
    """一条带来源的摘要。replaces 是本次 known 列表中的引用号。"""

    kind: Literal["fact", "episode"]
    title: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=500)
    evidence: str = Field(min_length=2, max_length=800, repr=False)
    day: date | None = None
    scope: Literal["global", "topic"] | None = None
    replaces: int | None = Field(default=None, ge=1)
    low_risk: bool = False


class MemorySearch(MemorySchema):
    query: str = Field(min_length=1, max_length=240)
    scene: Scene | None = None
    use: list[Literal[Dimension, "fact", "episode"]] = Field(default_factory=list, max_length=7)
    style_slots: list[Literal["order", "author", "length", "teaching"]] = Field(
        default_factory=list,
        max_length=4,
        description="只需部分协作偏好时，按顺序、分工、篇幅、讲解方式取用。留空表示不限。",
    )


class PortraitPlan(MemorySchema):
    scene: Scene
    one_off: bool = False
    signals: list[Observation] = Field(default_factory=list, max_length=4)


class Extraction(MemorySchema):
    """一次模型提取的完整响应。旧响应可省略 intent。"""

    intent: IntentKind = "facts"
    candidates: list[Candidate] = Field(max_length=10)
    claimed_save: bool = Field(
        default=False, description="answer 是否已经向用户声称本轮保存了记忆。不代表实际保存。"
    )
    portrait: PortraitPlan | None = None
    records: list[RecordSignal] = Field(default_factory=list, max_length=4)
    decisions: dict[MemoryField, FieldDecision] | None = None

    @model_validator(mode="after")
    def check_decisions(self) -> "Extraction":
        if self.decisions is not None:
            keys = {key for item in self.candidates for key in item.values}
            if self.decisions.keys() != keys:
                raise ValueError("每个候选字段需要且只允许一份决策")
        return self


class LiveExtraction(Extraction):
    """本轮的记忆提议。没有候选时也要明确给出意图、空列表和空决策对象。"""

    intent: IntentKind
    decisions: dict[MemoryField, FieldDecision]


class GlobalSignal(RecordSignal):
    scope: Literal["global"] = "global"


class GlobalObservation(Observation):
    scope: Literal["global"] = "global"


class GlobalPortrait(PortraitPlan):
    signals: list[GlobalObservation] = Field(default_factory=list, max_length=4)


class GlobalLiveExtraction(LiveExtraction):
    """非专题会话只有账户范围。由 Instructor 将可用范围传给模型并校验。"""

    records: list[GlobalSignal] = Field(default_factory=list, max_length=4)
    portrait: GlobalPortrait | None = None


@dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class MemoryDraft:
    """可为空的长期记忆草稿。用两类内容校验输入，保持现有字典访问与 asdict 存档格式。"""

    profile: dict[ProfileField, EducationLevel | str | int] = field(default_factory=dict)
    preferences: dict[PreferenceField, str | int] = field(default_factory=dict)

    # 先按对应模型检查类型，再移除未提供的字段。空值不能清除旧记录，休息 0 分钟要保留。
    @field_validator("profile", mode="before", json_schema_input_type=ProfileMemory)
    @classmethod
    def validate_profile(cls, value: object) -> dict:
        return ProfileMemory.model_validate(value).model_dump(exclude_none=True)

    @field_validator("preferences", mode="before", json_schema_input_type=StudyPreferences)
    @classmethod
    def validate_preferences(cls, value: object) -> dict:
        return StudyPreferences.model_validate(value).model_dump(exclude_none=True)


# 一次创建，供模型适配器和离线工具生成 JSON Schema、读写草稿 JSON。
draft_adapter = TypeAdapter(MemoryDraft)
