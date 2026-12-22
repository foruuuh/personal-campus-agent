"""保存反馈来自本轮实际操作，不引用预览值或未授权的旧资料。"""

import re
from dataclasses import dataclass
from typing import Literal


WriteStatus = Literal["saved", "unchanged", "cancelled", "failed"]


@dataclass(frozen=True)
class WriteReceipt:
    label: str
    status: WriteStatus
    fields: tuple[str, ...] = ()

    def text(self) -> str:
        detail = f"（{'、'.join(self.fields)}）" if self.fields else ""
        return {
            "saved": f"本机已保存{self.label}{detail}。",
            "unchanged": f"{self.label}无变化，无需重复保存。",
            "cancelled": f"已取消保存{self.label}。",
            "failed": f"{self.label}保存失败，请用本地命令核对。",
        }[self.status]


@dataclass(frozen=True)
class MemoryResult:
    """本轮最终结果快照。仅包含状态和字段标签，不携带旧值、证据或授权内容。"""

    receipts: tuple[WriteReceipt, ...] = ()
    skipped: str = ""
    pending: tuple[str, ...] = ()

    @property
    def write_summary(self) -> str:
        return "".join(receipt.text() for receipt in self.receipts) + self.skipped

    def reply(self, answer: str, *, statement_only: bool) -> str:
        summary = self.write_summary
        if self.pending:
            fields = "、".join(self.pending)
            summary += (
                f"这次没有修改{fields}。你希望长期记录什么？请在下一条消息中写明要设置的项目和值。"
            )
        topics = self.pending + tuple(
            name for receipt in self.receipts for name in (receipt.label, *receipt.fields)
        )
        return with_receipts(answer, summary, statement_only=statement_only, topics=topics)


# 单纯查旧资料、讲“如何保存文件”等场景也可能出现“保存”，不能一概删除。
_CLAIM = re.compile(
    r"(?:我(?:这边|已经|已|帮你|也)?|已经|已)?(?<!你)记(?:下|住)(?:来)?了(?!吗|没|么)"
    r"|(?:我|已|已经|本机|系统|帮你|为你)(?:已经|已|为你|帮你|给你)?(?:全部|都)?(?:记下|记住|存好|保存|存入|记录)"
    r"(?!的|文件|代码|图片|文档|到文件)"
    r"|(?:资料|称呼|偏好|学习习惯|档案|长期设置).{0,18}(?:更新好|改好|已更新|保存成功|已保存|写入)"
    r"|(?:终端|本机).{0,16}(?:确认|提示保存)|(?:我可以|我会|我来).{0,12}提议保存"
    r"|(?:以后|今后|下次)(?:我会|我就|就|都|会).{0,12}(?:叫你|喊你|称呼你|按这个|按每轮|按你的)"
    r"|(?:专注时长|休息时间|休息时长|长期偏好).{0,10}(?:已改为|已改成|改为|更新为)"
    r"|(?:需要我|要不要|要我|想让我).{0,20}(?:保存|记住|记录为|存为).{0,12}(?:资料|档案|偏好|习惯|称呼|长期)"
    r"|(?:已|已经)(?:为你|帮你)?(?:写入|更新|修改).{0,10}(?:资料|档案|偏好|习惯|称呼|记忆|专业|年级|学历|学校)"
)

# 兼容旧提取接口的否决信号。逐字段决策流程仅在展示正文时使用。
_DISPUTE = re.compile(
    r"不(?:会|予|应|再)?(?:将其|把它|为你)?(?:保存|存档|记入|写入|记录到)(?!文件|代码|图片|文档)"
    r"|不(?:会|应|能)(?:把|将).{0,15}(?:保存|存入|记入|写入|录入).{0,8}(?:记忆|资料|档案|偏好)"
    r"|(?:不是|并非|不属于)(?:你|本人)的(?:个人)?(?:信息|资料|习惯|偏好|真实情况)"
    r"|(?:只是|这是|属于|仅为|仅是)[^，,。！？]{0,12}(?:虚构|示例(?:文本|资料|数据)|演练|练习素材|测试数据|待处理文本|角色设定)"
)


def disputes_save(answer: str) -> bool:
    """跳过代码块，避免把 JSON 或示例程序里的文本当成模型判断。"""
    return any(_DISPUTE.search(line) for line, code in _lines(answer) if not code)


# 有真实回执时也去掉模型的重复追问。按句处理，保留计算、建议和代码。
_FEEDBACK = re.compile(
    r"(?:要不要|是否|需要我|要我|想让我|我来|我再|帮你|为你|我把|我也|我会|确认后)"
    r".{0,50}(?:保存|存入|存为|存成|记住|记下|记录|更新|改成|设为|长期偏好)"
    r"|(?:已(?:经)?|还没|没有|未|无需|不用|取消|尚未)(?:为你|帮你|给你)?(?:保存|记下|记住|记录|存入|更新)"
    r"|(?:希望我|让我)(?:帮你)?(?:记下|记住|存成)|(?:我)?记(?:下|住)了"
    r"|(?:以后|今后).{0,30}(?:我会|就按|会按)|(?:想把|要把).{0,12}(?:长期偏好|长期设置)"
    r"|(?:资料|偏好|习惯|称呼|设置).{0,16}(?:没有变化|无需更新|保存成功|确认后|保存失败)"
    r"|(?:终端|本机).{0,15}确认|(?:我|你)(?:之前|目前)?保存的(?:长期|个人|学习)"
)


def _lines(answer: str):
    in_code = False
    for line in answer.splitlines(keepends=True):
        fence = line.lstrip().startswith(("~~~", "```"))
        yield line, in_code or fence or line.startswith(("    ", "\t"))
        if fence:
            in_code = not in_code


def _task_answer(answer: str, *, has_receipt: bool, topics: tuple[str, ...]) -> tuple[str, bool]:
    kept = []
    removed = False
    for line, code in _lines(answer):
        if code:
            kept.append(line)
            continue
        for part in re.split(r"(?<=[。？！!?；])", line):
            feedback = _CLAIM.search(part)
            if has_receipt:
                feedback = _DISPUTE.search(part) or _FEEDBACK.search(part) or feedback
                # 只去掉针对本轮回执项目的权限说明和再确认。保留独立任务的正常问句。
                if not feedback and any(topic in part for topic in topics):
                    feedback = re.search(
                        r"(?:没有|不能|无法|无权|没法).{0,24}(?:工具|权限|保存|写入|修改|更新)"
                        r"|(?:确认|(?:要把|可以).{0,16}(?:修改|改成|更新)).{0,24}[？?]",
                        part,
                    )
            if not feedback:
                kept.append(part)
                continue
            removed = True
            prefix = part[: feedback.start()].rstrip()
            if prefix.endswith(("，", ",")) and prefix.rstrip("，, ") not in ("好", "好的", "收到"):
                # “两轮共 65 分钟，要我保存吗？”只删逗号后的追问。
                kept.append(prefix.rstrip("，, ") + "。")
            # “我记下了，两轮共 65 分钟。”保留后面的独立任务结果。
            tail = re.split(r"[，,]", part[feedback.end() :], maxsplit=1)
            if len(tail) == 2 and re.search(r"总计|共计|合计|共\s*\d|建议|可以先", tail[1]):
                if not _CLAIM.search(tail[1]) and not _FEEDBACK.search(tail[1]):
                    kept.append(tail[1].lstrip())
    return "".join(kept).strip("\n"), removed


def with_receipts(
    answer: str, summary: str, *, statement_only: bool, topics: tuple[str, ...] = ()
) -> str:
    if statement_only and summary:
        return summary

    body, removed = _task_answer(answer, has_receipt=bool(summary), topics=topics)
    if not summary:
        if not removed:
            return answer
        summary = "本轮未写入长期记忆。"
    body = body.rstrip()
    return f"{body}\n\n{summary}" if body else summary
