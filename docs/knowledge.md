# 深大图书馆办事指南

在主聊天里问「我毕业了，有电子校友卡，朋友是校外访客，我们分别怎么进图书馆？」，接着问「期末呢？能把书借走吗？」。助手结合身份和上文查阅条款。点击回答下方的标题可打开深大图书馆原页。公开指南可以说明办事流程，无法确认你的校园卡是否已开通、实时馆藏或当天是否临时限流。

## 收录范围

| 主题 | 馆方依据 | 可以问什么 |
| --- | --- | --- |
| 01.1 借还与续借 | [借阅权限](https://www.lib.szu.edu.cn/services/borrow/borrowing-privileges)、[外借](https://www.lib.szu.edu.cn/services/borrow/rule-of-borrow)、[还书与逾期](https://www.lib.szu.edu.cn/services/borrow/rule-of-return)、[续借](https://www.lib.szu.edu.cn/services/borrow/renew-and-appoint)、[自助借书](https://www.lib.szu.edu.cn/services/borrow/self-serve-borrow)、[自助还书](https://www.lib.szu.edu.cn/services/borrow/self-serve-return) | 额度、借期、代还、自助设备、逾期与续借限制 |
| 01.2 入馆与来访 | [出入馆管理办法](https://www.lib.szu.edu.cn/about/public-policy/01)、[参观与访问](https://www.lib.szu.edu.cn/about/visit) | 师生、校友、访客和团队入馆，特殊时段限制与参观联系 |
| 01.2 办证与用证 | [读者证服务指南](https://www.lib.szu.edu.cn/services/card)、[常见问题](https://www.lib.szu.edu.cn/about/faq) | 新生开通、不同身份材料、延期、挂失、退证、押金、门禁故障、校友与校外读者的权限 |
| 01.2 培训与咨询 | [新生指南](https://www.lib.szu.edu.cn/help/guide/student/newcome)、[联系我们](https://www.lib.szu.edu.cn/about/ask) | 培训通知渠道、咨询台位置、分馆电话和邮箱 |

按专题选取相关段落。入馆条件取自专项管理办法，校友在馆内如何使用资源取自常见问题。导航页、隐藏入口、个人借阅记录和内网公文不进入公开索引。联系信息以所问岗位明列的号码为准。

## 在本机使用

安装项目后就能查内置摘要。桌面端点「本地命令 → 查图书馆指南」，或在输入框发送 `/knowledge 代还`。这条命令只展示检索结果，无需大模型或校园账号。临时聊天关闭自动工具调用，仍可用这条命令在本机查询。

在项目根目录运行下面的命令，可以更新公开网页并查看检索到的原始段落。

```bash
uv run --locked --extra desktop -m app.knowledge sync
uv run --locked --extra desktop -m app.knowledge search "借书机一次能放几本"
```

同步只访问清单中的 12 个 HTTPS 地址。全部解析通过后，在一次 SQLite 事务里更新正文和词项。登录跳转、缺少必需章节或任一页失败都会保留原索引。聊天、打开应用和重启不会触发联网同步。

若之前只同步过 01.1，请运行一次 `sync`。清单不一致时先用完整的随包摘要，旧索引文件仍保留。馆方没有标注更新月的页面会显示「馆方未标注更新日期」，本机同步时间单独记录。

## 可选的本地混合检索

默认用词项查找。想让「多留一阵」这类口语也能找到续借条款，可以在本机安装一次[量化版中文 BGE](https://huggingface.co/Xenova/bge-small-zh-v1.5/tree/75c43b069aac4d136ba6bc1122f995fedcfd2781)。以下第一条命令会从 Hugging Face 获取约 24.5 MB 的权重和分词器，校验文件后为当前指南建向量索引。查询时只使用本机文件。

```bash
uv run --locked --extra desktop -m app.knowledge embed --download
uv run --locked --extra desktop -m app.knowledge search "书还没看完，我在哪儿点一下能多留一阵？" --explain
uv run --locked --extra desktop -m app.knowledge search "书还没看完，我在哪儿点一下能多留一阵？" --explain --lexical
```

已有相同版本的 `tokenizer.json` 和 `model_quantized.onnx` 时，可把 `--download` 换成 `--from-dir "模型目录"`。未同步网页时先索引随包摘要。以后 `sync` 会复用内容和模型版本相同的向量。单独运行 `embed` 可离线检查并补建索引。模型缺失、向量损坏或与现有正文不匹配时，应用自动使用词项检索，`--explain` 可查看排名和回退原因。

桌面启动器已包含运行依赖。只用命令行可以将 `--extra desktop` 换成 `--extra rag`，同步网页时再加 `--extra szu`。用 uv 启动聊天时也要保留相应扩展。

## 一次问答走过哪些代码

1. [来源清单](../app/knowledge/library.json)记录站内路径、标题、主题、更新月及内置摘要。`section_subjects` 可为某个章节提供更具体的索引主题。词项检索和向量检索使用相同标题，主题词不进入引用正文。
2. [采集器](../app/knowledge/collect.py)只提取官网正文。[入馆与办证解析器](../app/knowledge/library_access.py)展开办证表的行列合并，确保阅览和外借所需材料归到同一读者身份。常见问题按栏目合并完整问答。入馆许可整章保留，避免召回校友刷码的常规条件时漏掉考试期的限制。
3. [本地索引](../app/knowledge/index.py)保存正文和分词结果，默认返回最多三页。500 字以内的页面保留全文。长页先保留命中段和两路的优先片段，再按页内融合排名补齐，单页最多取三段、700 字。明确引用过的长页可在紧接着的追问中重新查证。
4. [检索工具](../app/knowledge/tools.py)接收主模型结合上下文提出的查询，只把相关文字与页面信息交给模型。模型可继续查其他条件。可用 `uv run --locked --extra desktop main.py --trace --no-extract` 查看调用过程。
5. [复核器](../app/answer_review.py)判断回答与条款是否相符。程序核对所选摘句出自本轮依据，从清单生成链接。纯指南回答还会对号码与邮箱做字面核对。若追问沿用新查询未覆盖的联系方式，只重读紧邻上轮引用过的公开页，把有对应值的片段交给复核器。一个号码属于哪个岗位、条款适用于哪类人仍需要模型判断。
6. 当追问与上轮依据冲突，复核器可通过同一个只读工具把资料交给主模型重答。若两次生成的解释都不可靠，[证据处理模块](../app/knowledge/evidence.py)可以展示核实过的完整条款，保留原句里的否定词、条件和适用对象。没有可靠片段时明确告知无法确认。

例如，先问「研一可以借几本外文书」，再追问「换成本科生呢」。第二轮需要重新核对[借阅权限表](https://www.lib.szu.edu.cn/services/borrow/borrowing-privileges)里本科生那一行。聊天历史负责说明你在问什么，表格提供相应读者的额度。还书时也要区分[馆方建议的核查时间](https://www.lib.szu.edu.cn/services/borrow/self-serve-return)和一本书实际办妥归还的时间。

## 怎么读排名

- **词项检索**　[词项打分](../app/knowledge/retrieval.py)结合中文双字、三字片段的 IDF 加权重合度和 SQLite FTS5 的 BM25 名次。BM25 命中片段可额外获得 `0.2 / 名次`。没有 FTS5 时仍可按重合度检索。
- **语义检索**　[编码器](../app/knowledge/embedding.py)把标题、主题和正文编码为归一化的 512 维向量。[向量索引](../app/knowledge/vectors.py)存入 SQLite。查询时只需编码问题一次，和所有片段做点积，得到余弦相似度。
- **倒数排名融合（RRF）**　每路先取各页最高分片段，默认各留四页参与融合。同一页在每路最多得一次分。两路按页面编号合并，分别贡献 `1 / (60 + 名次)`，未上榜的一路贡献零。总分相同时优先向量排名靠前的页面。最后取前三页交给模型。

例如查「图书续借操作入口」，如果续借页在词项路排第一、向量路排第二，它的融合分就是 `1/61 + 1/62 ≈ 0.03252`。这个数只用于排序。即使问题超出收录范围，向量检索也能给出相对接近的页面，回答仍需找到支持结论的原文。

## 数据位置

索引默认在个人数据库所在目录的 `knowledge/guides.sqlite3`，可用环境变量 `CAMPUS_KNOWLEDGE_PATH` 指定独立文件。模型放在索引旁的 `models/版本号/`。指南与聊天记录分开存放。仓库只带来源和整理过的摘要。未同步或正文索引损坏时自动使用内置摘要，页面更新月和本机同步时间分别记录。

在 AI 对话中，问题和相关公开片段会随对话发给配置的模型。图书馆检索不调用统一身份认证，不访问个人借书记录。查询时效敏感的事项请核对馆方最新通知。
