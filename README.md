<div align="center">

# 校园助手

**面向深圳大学学生的个人 AI 桌面助手**

查公文、问办事流程、约场地、管待办，在一个窗口里说一句话就能开始。<br>
它记得你的课题和习惯，重要的事由你点头才会去做。

![Python](https://img.shields.io/badge/Python-3.13-8f3553?style=flat-square)
![桌面端](https://img.shields.io/badge/桌面端-Windows%20%7C%20macOS-8f3553?style=flat-square)
![界面](https://img.shields.io/badge/界面-PySide6-8f3553?style=flat-square)
![模型](https://img.shields.io/badge/模型-DeepSeek-8f3553?style=flat-square)
![数据](https://img.shields.io/badge/数据-保存在本机-8f3553?style=flat-square)

[功能](#功能) · [快速开始](#快速开始) · [工作原理](#工作原理) · [使用说明](#使用说明) · [数据与隐私](#数据与隐私)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/today-dark.webp">
  <img src="docs/images/today.webp" alt="首页：今天的待办、未读公文和校园服务入口" width="900">
</picture>

</div>

> [!NOTE]
> 这是个人开发的项目，与深圳大学官方应用相互独立。校徽取自学校官网的[深大标识](https://www.szu.edu.cn/xxgk/sdbs.htm)。<br>
> 本页图片是程序的真实界面，其中的待办、公文、场馆和对话均为示例。

## 功能

### 办事流程，问一句就有出处

问「校园卡丢了怎么办」「本科成绩怎么复查」「在校外怎么访问内网」。回答依据收录的学校公开指南，附上来源，点开就是学校原页。没有网络时，也能用 `/knowledge 研究生电子成绩单` 在本机检索。[查看收录范围](docs/knowledge.md)

<div align="center">
<img src="docs/images/guide.webp" alt="询问校园卡挂失，回答附带学校原页链接" width="820">
</div>

### 约场地，先比较再决定

说「明晚七点想打球，粤海和丽湖哪边有场」，它会分别查询两边的余量，排好可约时段。也可以自己在场馆页按校区、项目和日期挑选。

<div align="center">
<img src="docs/images/venue-chat.webp" alt="在聊天中对比两个校区的可约时段" width="820">
</div>

<table>
<tr>
<td width="58%"><img src="docs/images/venues.webp" alt="场馆页面：按时段查看每块场地的余量和价格"></td>
<td width="42%"><img src="docs/images/booking-confirm.webp" alt="预约确认卡，包含场地、时间、价格和提醒选项"></td>
</tr>
<tr>
<td align="center">每块场地的余量和价格</td>
<td align="center">确认后才提交，付款由你本人完成</td>
</tr>
</table>

### 公文通，只看和你有关的

定时同步校内通知，按你的专业、研究方向和兴趣推荐。可以接着问「这周有哪些计算机视觉相关的讲座？」「第二场主要讲什么？」。打开过的正文可以离线重读。

<div align="center">
<img src="docs/images/notices.webp" alt="公文通收件箱，支持未读、离线可读和为我推荐" width="820">
</div>

### 换个对话，它还记得

为什么选这个论文方向、平时习惯怎么学习，隔几天再问也能接上。每条记忆都能查看、修改或忘记，也可以设为仅保存在本机。

<div align="center">
<img src="docs/images/memory.webp" alt="询问论文选题原因，右侧显示已保存的个人记忆" width="820">
</div>

### 还有这些

| | |
| --- | --- |
| **待办** | 一句话添加多项，按名称或序号改期、批量删除。临近截止会提醒，删除后可以恢复。 |
| **每日简报** | 从近期待办、未读公文和个人目标中，挑出今天值得关注的事。 |
| **荔园小巴** | 查看实时位置，或直接问「粤海北门到汇星楼的小巴还有多远？」。设好距离，快到站时提醒你。 |
| **专题会话** | 为论文、课程或实习单独开一个会话，回到主聊天就能看到各专题的进展。 |
| **深色模式** | 可跟随系统切换。 |

## 快速开始

支持 Windows x64 和 macOS 14 及以上版本（Apple 芯片或 Intel）。先安装 [uv](https://docs.astral.sh/uv/)，然后获取代码。

```bash
git clone https://github.com/foruuuh/personal-campus-agent.git
cd personal-campus-agent
```

**先看看界面**　本地模式不需要 API 密钥。

```bash
uv run --locked --python 3.13 --extra desktop -m app.desktop --local
```

**启用 AI 对话**　将 [`.env.example`](.env.example) 复制为 `.env`，填入 DeepSeek 的 `LLM_API_KEY`，再运行：

```bash
uv run --locked --python 3.13 --extra desktop -m app.desktop
```

也可以直接双击启动，Windows 用 [CampusAgent.cmd](CampusAgent.cmd)，macOS 用 [校园助手.command](校园助手.command)。

不同功能需要的条件：

| 功能 | API 密钥 | 校园账号 |
| --- | :---: | :---: |
| 管理待办、离线检索公开指南、小巴地图与提醒 | 不需要 | 不需要 |
| AI 对话、办事问答、长期记忆 | 需要 | 不需要 |
| 同步公文通、查询和预约场馆 | 不需要 | 需要 |
| 在聊天中查公文、约场馆 | 需要 | 需要 |

## 工作原理

```mermaid
flowchart LR
    U([你的问题]) --> A[主模型<br>决定查什么]
    A -->|查询| T[工具<br>指南 · 公文 · 场馆 · 小巴 · 记忆]
    T -->|结果| A
    A -->|预约、改待办| C{你来确认}
    C -->|同意| D[执行并给出回执]
    C -->|拒绝| E[不做改动]
    D --> A
    E --> A
    A --> R[核对依据] --> O([回答与出处])
```

- **自己规划步骤**　主模型可以连续调用多轮工具，根据上一步的结果决定下一步。
- **回答要有依据**　涉及学校资料和操作结果的草稿，会由另一次只读请求对照原文核对，不符时退回修改。
- **操作结果不靠模型说**　预约和待办的回执由程序根据实际执行结果生成。
- **记忆有版本**　决定改变后保留旧版本，检索时只使用当前有效的内容。

想读代码，可以从这两篇开始：[一轮对话的完整过程](docs/runtime.md)、[办事指南的采集、检索和引用](docs/knowledge.md)。

## 使用说明

<details>
<summary><b>校园账号与登录</b></summary>
<br>

游客也能聊天、查公开指南、管理待办和使用小巴。点击左下角「游客模式」登录后，公文通和体育场馆会自动连接，需要 Chrome 或 Playwright Chromium。开启「保持登录」后，重启时会尝试恢复有效会话。后台不会提交密码。

后台连接优先使用 Playwright 的独立无窗口浏览器。首次安装或升级 Playwright 后，可运行以下命令，避免后台连接唤起系统 Chrome。

```bash
uv run --locked --extra desktop -m playwright install --no-remove chromium-headless-shell
```

游客和每个账号都有独立的本机工作区。升级后首次登录可选择是否归入旧资料。「退出登录」回到游客并清除本机校园会话，「退出并忘记账号」还会移除保存的密码。两种操作都会保留该账号的聊天、记忆和待办。[了解会话恢复与旧资料归属](docs/accounts.md)

</details>

<details>
<summary><b>公文同步与推荐</b></summary>
<br>

打开公文通会自动刷新。想在聊天时也收到新公文，在「公文通 → 同步与提醒」选择每 15、30、60 或 120 分钟更新，并打开「为我推荐」。首次导入不推送，之后只提醒新增未读的相关公文。应用退出后停止同步，重新启动并恢复会话后继续。

可选的「模型精筛」默认关闭。开启后会把新增未读公文标题、可共享的全局兴趣和研究方向发给当前模型，可能产生费用。每次同步最多精筛 60 条，超出部分、仅本地模式或请求失败时使用本机匹配。

</details>

<details>
<summary><b>场馆预约与付款</b></summary>
<br>

确认场地、时段和报价后提交，待支付订单会打开应用内的校方支付窗口，由你本人付款，助手不代付。也可以在「体育场馆 → 我的预约」或[校方我的预约](https://ehall.szu.edu.cn/qljfwapp/sys/lwSzuCgyy/index.do?t_s=1705628616858#/myBooking)继续支付或取消。

预约生效后，按确认卡选项创建待办及到场提醒。请保持应用运行、联网并保持校园账号可用，以便核对订单并提醒。退费以校方记录为准。未能核实结果时先查订单，避免重复提交。

</details>

<details>
<summary><b>待办提醒与每日简报</b></summary>
<br>

**待办提醒**　在「设置 → 待办提醒」调整时间。默认提前 30 分钟提醒，全天待办在当天 09:00 提醒。每个截止时间逾期后只提醒一次，全天待办在次日设置的时刻提醒。关闭横幅不会删除任务，确认删除后仍可从「已取消」恢复。场馆联动待办沿用预约提醒。

**每日简报**　在「设置 → 每日简报」调整时间和排序方式。默认每天 08:30 在应用内提醒，错过后当天补发，没有值得关注的事项时保持安静。简报只用本机已同步的公文。可在「个人记忆 → 关于我」维护适用于所有会话的目标。

提醒需要应用运行、电脑唤醒。公文、待办和简报都可单独开启系统通知，系统通知只显示数量。

</details>

<details>
<summary><b>荔园小巴</b></summary>
<br>

在侧栏打开[深大实时地图](https://kpeak.szu.edu.cn:8443/)，点右上角「到站提醒」选择上车站和提醒距离，切回聊天也能继续等车。本地模式也可联网使用。

助手同一时间只保留一条提醒，触发一次或满 30 分钟后结束。请保持应用运行、电脑唤醒。车辆定位过期或方向不明时暂停判断。

</details>

<details>
<summary><b>接入外部工具（MCP）</b></summary>
<br>

默认关闭。在左侧「外部工具」打开「arXiv 论文」，就能在聊天里查论文，也可以在 `mcp.json` 中接入其他 MCP 服务。助手只能使用白名单里的工具，默认只放行只读工具。Intel Mac 暂不支持。[配置方法与安全说明](docs/mcp.md)

<img src="docs/images/papers.webp" alt="在聊天中列出 arXiv 论文，可读摘要或打开原文" width="820">

</details>

## 数据与隐私

聊天历史、个人记忆、待办和公文保存在本机 SQLite 中，使用云端模型时会按需发送完成回答所需的部分。

| 系统 | 默认位置 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\PersonalCampusAgent\campus.db` |
| macOS | `~/.local/share/personal-campus-agent/campus.db` |

升级时优先沿用原库，也可用 `CAMPUS_DB_PATH` 指定路径。

<details>
<summary><b>哪些内容会发送给模型</b></summary>
<br>

- **对话**　同一会话的问答、相关待办、公文、画像及获准的跨会话记忆摘要会按需发送。
- **自动召回**　会额外用一次只读模型请求，从最多 6 条候选摘要中筛选，未入选的候选也会在这次请求中发送。「仅本机」资料不参与检索。
- **后台学习**　开启「回复后在后台学习」后，会额外调用模型分析本轮问答、同会话最近两轮摘录及允许使用的相关摘要。桌面端已归档的待审建议随重启保留。可在偏好设置中暂停，终端可用 `--no-extract`。
- **外部 MCP 服务**　默认关闭。开启后，查询参数会发送给你配置的第三方服务，返回的资料会发给模型。
- **每日简报的「智能排序」**　默认关闭。开启后，定时生成与主动查看共用每个工作区每天一次的请求额度，候选资料包括近期未读公文标题、待办标题和优先级及截止时间、可共享的全局目标，可能产生费用。模型不可用或资料变化使原建议失效时，改用本机整理。关闭后会清除保存的简报建议。

跨会话查看原话、新建或删除待办、修改待办内容前会单独确认。只改待办状态或优先级时直接生效，可以随时改回。

</details>
