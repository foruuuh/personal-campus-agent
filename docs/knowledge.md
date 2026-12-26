# 深大图书馆借还与续借

在聊天里直接问「图书馆的书能续借几次？」。接着问「已经被别人预约了呢？」，助手会结合上文核对适用条款。点击回答下方的指南标题可查看深大图书馆原页。公开指南可以说明怎样核对个人应还日，无法查询你的借阅记录或代办续借。

## 在本机使用

安装项目后就能查内置摘要。桌面端点「本地命令 → 查图书馆指南」，或在输入框发送 `/knowledge 代还`。这条命令只展示检索结果，无需模型或校园账号。临时聊天关闭自动工具调用，仍可用这条命令在本机查询。

在项目根目录运行下面的命令，可以更新公开网页并查看检索到的原始段落。

```bash
uv run --locked --extra szu -m app.knowledge sync
uv run --locked --extra szu -m app.knowledge search "借书机一次能放几本"
```

已经安装桌面端时可把上面的 `--extra szu` 换成 `--extra desktop`，让 uv 保留桌面依赖。同步只访问清单中的 6 个 HTTPS 地址，遇到登录跳转、页面结构变化或任一页失败时保留上一份索引。聊天、打开应用和重启均不会触发同步。

## 一次问答走过哪些代码

1. [来源清单](../app/knowledge/library.json)记录馆方页面、主题、更新月及内置摘要。范围包括[借阅权限](https://www.lib.szu.edu.cn/services/borrow/borrowing-privileges)、[外借](https://www.lib.szu.edu.cn/services/borrow/rule-of-borrow)、[还书与逾期](https://www.lib.szu.edu.cn/services/borrow/rule-of-return)、[续借](https://www.lib.szu.edu.cn/services/borrow/renew-and-appoint)、[自助借书](https://www.lib.szu.edu.cn/services/borrow/self-serve-borrow)和[自助还书](https://www.lib.szu.edu.cn/services/borrow/self-serve-return)。
2. [采集器](../app/knowledge/collect.py)用 Beautiful Soup 从官网正文中取出相关条款。借阅表按读者类别展开，续借条件和例外保存在同一段，菜单与页脚不参与检索。
3. [本地索引](../app/knowledge/index.py)把正文及分词结果放入独立的 SQLite 文件。用中文双字、三字片段匹配问题，结合 SQLite FTS5 的 BM25 排序和按词频加权的重合度选择相关段落。短文会补齐同页条款，默认返回最多三页。没有 FTS5 时仍可按词项重合度检索。
4. [检索工具](../app/knowledge/tools.py)接收主模型结合上下文提出的查询，只把相关文字与页面信息交给模型。模型可继续查其他条件。可用 `uv run --locked --extra desktop main.py --trace --no-extract` 查看调用过程。
5. [复核器](../app/answer_review.py)判断回答与条款是否相符。程序核对所选摘句确实出自本轮依据，再从清单生成链接。紧接着的追问可以重读上轮引用的页面。该校验能检查出处，语义仍依赖模型判断。
6. 当追问与上轮依据冲突，复核器可通过同一个只读工具把资料交给主模型重答。若两次生成的解释都不可靠，[证据处理模块](../app/knowledge/evidence.py)可以展示核实过的完整条款，保留原句里的否定词、条件和适用对象。没有可靠片段时明确告知无法确认。

例如，先问「研一可以借几本外文书」，再追问「换成本科生呢」。第二轮需要重新核对[借阅权限表](https://www.lib.szu.edu.cn/services/borrow/borrowing-privileges)里本科生那一行。聊天历史负责说明你在问什么，表格提供相应读者的额度。还书时也要区分[馆方建议的核查时间](https://www.lib.szu.edu.cn/services/borrow/self-serve-return)和一本书实际办妥归还的时间。

## 数据位置

索引默认在个人数据库所在目录的 `knowledge/guides.sqlite3`，可用环境变量 `CAMPUS_KNOWLEDGE_PATH` 指定独立文件。指南与聊天记录分开存放。仓库只带来源和整理过的摘要。未同步或索引损坏时自动使用内置摘要，页面更新月和本机同步时间分别记录。

在 AI 对话中，问题和相关公开片段会随对话发给配置的模型。图书馆检索不调用统一身份认证，不访问个人借书记录。查询时效敏感的事项请核对馆方最新通知。
