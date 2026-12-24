"""记忆的输入和内容结构。这里只描述数据，不调用模型、不授权、不读写 SQLite。"""

from dataclasses import field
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
from app.working_memory import HistoryTopic

IntentKind = Literal["facts", "mixed", "material", "blocked", "none"]
RequestKind = Literal["inspect", "compare", "change", "contextual"]
HistoryScope = Literal["standalone", "recent", "conversation"]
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


class Candidate(MemorySchema):
    """模型对一段原话的解释。should_save 是建议，不能代替用户的确认。"""

    subject: Literal["self", "other", "unknown"]
    certainty: Literal["confirmed", "tentative", "unknown"]
    duration: Literal["long_term", "temporary", "unknown"]
    should_save: bool
    evidence: str = Field(min_length=1, max_length=512)
    # 兼容已有模型输出。一条证据可以同时提到专业和时长，保留原值供逐字段核验。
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


class PortraitPlan(MemorySchema):
    scene: Scene
    keywords: list[ProfileText] = Field(default_factory=list, max_length=5)
    one_off: bool = False
    use: list[Dimension] = Field(default_factory=list, max_length=5)
    signals: list[Observation] = Field(default_factory=list, max_length=4)


class Extraction(MemorySchema):
    """一次模型提取的完整响应。旧响应可省略 intent。"""

    intent: IntentKind = "facts"
    request_kind: RequestKind = Field(
        default="contextual",
        description="本轮用户希望得到的结果，独立于话题和记忆保存意图，不代表操作授权",
    )
    needs_evidence: bool = Field(
        default=True,
        description="依赖真实数据、外部来源或操作的回答需要核实，纯闲聊或知识讨论为 false",
    )
    history_scope: HistoryScope = "conversation"
    history_topics: list[HistoryTopic] = Field(default_factory=list, max_length=3)
    history_terms: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="用户原话中用于回指的事物名称或主题词，无具体名称时为空",
    )
    candidates: list[Candidate] = Field(max_length=10)
    portrait: PortraitPlan | None = None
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
