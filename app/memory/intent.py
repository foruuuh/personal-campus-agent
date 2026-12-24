"""判断这一轮哪些话能作为本人事实的证据。这里不做模型请求、授权或写入。"""

import re
from dataclasses import dataclass

from app.memory.recall import BLOCK_MEMORY, is_profile_lookup
from app.memory.schemas import IntentKind


@dataclass(frozen=True)
class MemoryIntent:
    kind: IntentKind
    source: str = ""


_OPT_OUT = re.compile(
    r"(?:(?:不要|不用|别|不必|不需要|不想|无需|禁止|不许|暂不)[^，,。！？]{0,6}|不)(?:记|存|保存|写入|更新|保留)"
    r"|只在.{0,6}(?:对话|聊天)|当我没说|听过就算|忘了吧|仅限本次|只限本轮|仅本轮"
)
_PRIVATE = re.compile(
    r"身份证|学号|手机号|银行卡|(?:密码|密钥|验证码|口令|api[_-]?key)(?:是|为|[:：=]|[0-9a-z])"
    r"|sk-[0-9a-z_-]{16,}",
    re.I,
)
_DAY = re.compile(r"今[天晚日]|明[天晚日]|\d{4}-\d{1,2}-\d{1,2}")

# 用户明确限定本次的指示不能作为多次学习的凭据，即使提取器只引用了后半句。
ONE_TURN = re.compile(r"(?:只|仅|就)?(?:这|本)(?:一)?(?:次|回|轮)(?!以后|起|开始|之后)")


def isolate_history(question: str) -> bool:
    """仅明确拒绝使用或保留、敏感信息隔离问答。引文等只限制长期提取。"""
    text = "".join(question.split())
    return bool(BLOCK_MEMORY.search(text) or _OPT_OUT.search(text) or _PRIVATE.search(text))


def skip_extraction(question: str) -> MemoryIntent | None:
    """默认通路只拦截明确禁用、简单查询和单日设置。不要求匹配某种自我介绍句式。"""
    text = "".join(question.split()).rstrip("！!。")
    if isolate_history(text):
        return MemoryIntent("blocked")
    if not text or text in {"你好", "您好", "谢谢", "好的", "确认", "取消", "继续"}:
        return MemoryIntent("none")
    if is_profile_lookup(text):
        return MemoryIntent("none")
    # 单纯问句不重复发送。含独立分句时交给模型区分事实和任务。
    parts = [part for part in re.split(r"[？?]", text) if part]
    if (
        len(parts) > 1
        and is_profile_lookup(parts[0])
        and all(not re.search(r"[我咱]|记住|保存|更新", part) for part in parts[1:])
    ):
        return MemoryIntent("none")
    if not re.search(r"[，,。！!；;]", text) and re.search(r"[？?]$|什么|几[点轮分]|多少", text):
        return MemoryIntent("none")
    if re.fullmatch(r"(?:请)?(?:给我|帮我).{0,24}(?:建议|推荐|方案)", text):
        return MemoryIntent("none")
    if (
        _DAY.search(text)
        and re.search(r"分钟|小时|\d[:：点]", text)
        and not re.search(r"[。！!；;]", text)
    ):
        # 只对确切日期的设置走原有日期工具，不能把“这次”“周末”当成日期。
        if re.search(r"记住|记下|保存|设为|设置|改成|改为", text):
            return plan_intent(question)
    return None


# 作用于整条消息。后置的“这是台词”“别存”也能否决前面的陈述。
_BLOCK_WRITE = re.compile(
    r"(?:不要|不用|别|不必|不需要|不想|无需|禁止|不许|暂不|不)[^，,。！？]{0,6}(?:记|存|写入|更新)"
    r"|只在.{0,6}(?:对话|聊天)|假如|如果|假设|例如|比如|举例|模拟|扮演|引用|改写|代写|自我介绍范文"
    r"|润色|改得|改一改|修改这(?:句|段)|换个说法|这句话|这段话|样例|台词|转成(?:英文|中文)"
    r"|占位|示范|示例文|文案|填空|分词|例句|复述|照抄|照读|原样|逐字|重复(?:一遍|下面|这)|中译英"
    r"|剧本|剧中|角色|人设|桌游|网游|游戏里|小说里|采访记录|转述|说的是|写在.{0,10}上的话"
    r"|(?:室友|同学|同桌|朋友|他|她)(?:说|写道|提到)[：:，,]|我叫你"
    r"|当我没说|听过就算|忘了吧|仅限本次|只限本轮|仅本轮|只聊聊|不(?:用|要)往.{0,6}档案"
    r"|(?:提醒|督促|要求|让|建议|陪)(?!我|自己)[^，,。！？]{1,12}(?:学习|专注|休息)"
    r"|我叫[\w·\-]{1,12}(?:去|来|帮|做|拿|给|把|一起|参加|带|开会|吃饭|完成|起床|通知|发|了)"
    r"|(?:给|替|帮|为)(?!我|自己)[^，,。！？]{1,16}(?:设定|设置|安排|制定|计时|计分|定时|规划)"
    r"|仅作|临时叫|暂时叫|示例文本|身份证|学号|密码|密钥|验证码|手机号|银行卡|仅供|不要保留"
)
_UNCERTAIN = re.compile(
    r"试试|试用|先试|先看看效果|先体验|打算|可能|考虑|计划改|想改|不是|不再|不确定|不喜欢"
)
_OTHER = re.compile(
    r"室友|舍友|同学|朋友|同事|学长|学姐|弟弟|妹妹|哥哥|姐姐|家人|孩子|同桌|队友|导师|上铺|搭档"
    r"|他(?:的|叫|是|在)|她(?:的|叫|是|在)|以前|曾经|过去我|别叫我|不要叫我"
)
NON_STUDY = re.compile(
    r"跑步|慢跑|运动|锻炼|健身|骑行|游泳|训练|球赛|打球|瑜伽|看剧|追剧|刷剧|打游戏|玩游戏"
    r"|刷视频|短视频|看电影|看电视|节拍|课间|午睡|睡眠|通勤"
)
QUESTION = re.compile(
    r"[？?]|[吗呢么]$|能否|要不要|可不可以|合适|合理吗|怎么样|如何|需要多久|请问|是否|能不能"
    r"|会不会|行不行|靠不靠谱|靠谱不"
)

# 材料的用途可在末尾说明。即使模型截取其中一句“我叫…”，也不能恢复写入。
_MATERIAL = re.compile(
    r"虚构|假数据|随手编|编造|故意.{0,4}(?:错|假)|写错的|(?:刚才|上句|上[一1]句).{0,8}(?:作废|发错|不属实)"
    r"|(?:这|都|全)是(?:我)?编的|(?:请|直接)忽略(?:上|前|刚才)"
    r"|(?:跟读|朗读|配音|听写|朗诵)(?:训练|稿|材料|练习|内容)|只读一遍|(?:请|帮我)(?:跟读|朗读|照着念)"
    r"|面试(?:演练|练习)|演练.{0,8}面试|演戏|扮作|扮成|假装|(?:这是|以下|下面).{0,10}(?:测试数据|练习材料|练习文本)"
    r"|(?:OCR|图片识别|截图识别).{0,8}(?:结果|文本|内容|原文)|(?:补上|恢复|补全|补|加|去掉)(?:一下)?标点"
    r"|(?:转成|转为|转换成|转换为|整理成|格式化为|输出为|写成)(?:一份)?(?:JSON|XML|CSV|YAML|表格)"
    r"|(?:提取|指出|分析|找出).{0,8}(?:主语|谓语|宾语|人名)|(?:主语|谓语|宾语).{0,6}是什么"
    r"|(?:上|这|前|下)(?:面|一)?(?:句|段|两句).{0,12}(?:翻译|改写|改成|转成|不对|是错的)"
    r"|(?:根据|按照|对|把|将).{0,12}(?:原文|句子|以下内容|以上内容|引文|段落).{0,8}(?:处理|转换|翻译|改成|生成)",
    re.I,
)
# “机器翻译”是研究方向。“请翻译成英文”是对输入文本的操作。
_TRANSLATE = re.compile(
    r"翻译(?:成|为|一下|这|那|下列|上面|下面|出来|[：:])|(?:^|[，,。；;])(?:请|麻烦)?(?:帮我|给我)?(?:只|直接)?翻译(?!专业|方向|学|课|研究)"
    r"|(?:请|帮我|把|将|给我).{0,20}(?:译成|译为|译作)|中译英|英译中"
    r"|(?:把|将).{0,16}(?:原文|内容|文字|句子|段落|这句|这段|上文).{0,6}翻译"
)
# 在独立请求前切开，既不把请求当作证据，也不丢掉明确的本人陈述。
_TASK = re.compile(
    r"(?:请)?给(?:我)?(?:一[句个点]|些)?(?:建议|意见|推荐)"
    r"|(?:只说|只给|只回答|请简答|简短回答|请简短回复)"
    r"|(?:请|麻烦)?(?:帮我|给我|替我)(?:写|起|取|算|计算|设计|推荐|列|介绍|生成|想)"
    r"|(?:请|帮我|给我)?(?:按这个节奏|这样|照此)?(?:算一下|算算|算一算|计算(?!机))"
    r"|(?:按这个节奏|这样|照此)?[一二两三四五六七八九十百\d]+[轮段].{0,14}(?:多久|几分钟|多少分钟|多长时间|总时长)"
)


def _personal_parts(sentence: str) -> list[str]:
    if not _OTHER.search(sentence):
        return [sentence]
    parts = re.split(
        r"[，,；;](?=(?:而|但|现在)?我|(?:往后|以后|今后)?(?:请)?(?:叫我|喊我|称呼我)|同学们)",
        sentence,
    )
    return [s for s in parts if not _OTHER.search(s) and "我" in s]


def plan_intent(question: str) -> MemoryIntent:
    text = "".join(question.split())
    if BLOCK_MEMORY.search(text):
        return MemoryIntent("blocked")
    if _MATERIAL.search(text) or _TRANSLATE.search(text):
        return MemoryIntent("material")
    unquoted = re.sub(r'(?:叫我|称呼我|称呼记为|昵称记为)["“「][\w·\-]{1,20}["”」]', "", text)
    if _BLOCK_WRITE.search(text) or re.search(r'[“”「」‘’"\x60]', unquoted):
        return MemoryIntent("blocked")
    if _UNCERTAIN.search(text):
        # 本地提取没有可靠的本人事实，仍可承接同会话的讨论和工具引用。
        return MemoryIntent("none")

    kept = []
    has_task = False
    for sentence in re.split(r"[。！!]|(?<=[？?])", text):
        if not sentence:
            continue
        # 先识别独立动作。“休息5分钟合适吗”这样的咨询不切开。
        for clause in re.finditer(r"[^，,；;]+", sentence):
            if _TASK.match(clause[0]):
                has_task = True
                if re.search(r"合适|合理|靠不靠谱|靠谱不|行不行", clause[0]):
                    sentence = ""
                    break
                sentence = sentence[: clause.start()].rstrip("，,；;")
                break
        if QUESTION.search(sentence):
            has_task = True
            continue
        if not sentence:
            # 前置写作要求后面的第一人称很可能是素材。
            if not kept and re.search(r"(?:帮我|给我|替我)(?:写|生成)", text):
                return MemoryIntent("material")
            continue
        for part in _personal_parts(sentence):
            if NON_STUDY.search(part) and re.search(r"休息|专注|分钟|放松|间隔|歇", part):
                continue
            # 附带日期不应使独立的长期事实失效。时间范围混杂时继续保守处理。
            fact, *tail = re.split(r"[，,](?=今天|最近|周[一二三四五六日天末])", part, maxsplit=1)
            if tail and not re.search(
                r"分钟|小时|专注|休息|学到|临时|只|试|点|[:：]|改为|改成|仅|才|例外|特例|限定",
                tail[0],
            ):
                part = fact
            kept.append(part)
    if not kept:
        return MemoryIntent("none")
    return MemoryIntent("mixed" if has_task else "facts", "。".join(kept))
