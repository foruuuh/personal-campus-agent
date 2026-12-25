# Personal Campus Agent

面向深圳大学学生的个人 AI 桌面助手。在一个窗口里查公文、安排待办、跟进课题进展。你可以接着上次的对话往下聊，也能查看和纠正助手记住的内容。

本项目由个人开发。校徽取自深圳大学官网的[深大标识](https://www.szu.edu.cn/xxgk/sdbs.htm)，项目与学校官方应用相互独立。

## 它能帮你做什么

- **查深大公文通**　定时同步校内通知，按专业、研究方向和兴趣推荐公文。问一句「这周有哪些计算机视觉相关的讲座？」，再追问「第二场主要讲什么？」。
- **等荔园小巴**　在侧栏打开[深大实时地图](https://kpeak.szu.edu.cn:8443/)，或直接问「粤海北门到汇星楼的小巴还有多远？」。点右上角「到站提醒」选择上车站和提醒距离，切回聊天也能继续等车。
- **管理待办**　在聊天里一次添加多项任务，按名称或序号改期、批量删除。提交前统一预览，误点取消后可以说「刚才点错了，继续吧」。
- **跟进长期计划**　为论文、课程或实习建立专题会话，回到主聊天就能查看各专题已确认的任务和进展。
- **管理个人记忆**　助手回复后在后台学习协作偏好，发现新的个人资料时会放进「个人记忆 → 待审核」。你也可以直接说「请记住我的专业是电子信息」，确认后立即保存。

## 快速开始

桌面端使用 PySide6，面向 Windows x64 和 macOS 14 及以上版本（Apple 芯片或 Intel）。安装 [uv](https://docs.astral.sh/uv/) 后，在项目根目录运行以下命令即可体验本地模式，无需 API 密钥。

```bash
uv run --locked --python 3.13 --extra desktop -m app.desktop --local
```

**启用 AI 对话**　将 [`.env.example`](.env.example) 复制为 `.env`，填入 DeepSeek 的 `LLM_API_KEY`，然后运行以下命令。也可以直接双击启动，Windows 用 [CampusAgent.cmd](CampusAgent.cmd)，macOS 用 [校园助手.command](校园助手.command)。

```bash
uv run --locked --python 3.13 --extra desktop -m app.desktop
```

**启用公文通**　需要 Chrome 或 Playwright Chromium。打开侧栏「公文通」，点击「登录并同步」，在应用内完成深大统一身份认证。勾选记住登录信息后，凭据保存在 Windows 凭据管理器或 macOS 钥匙串。

**荔园小巴**　地图和本机提醒在本地模式也可联网使用。助手同一时间只保留一条提醒，触发一次或满 30 分钟后结束。请保持应用运行、电脑唤醒。车辆定位过期或方向不明时暂停判断。

## 数据与隐私

聊天历史、个人记忆、待办和公文保存在本机 SQLite 中。Windows 新安装默认使用 `%LOCALAPPDATA%\PersonalCampusAgent\campus.db`，macOS 使用 `~/.local/share/personal-campus-agent/campus.db`。升级时优先沿用原库，也可用 `CAMPUS_DB_PATH` 指定路径。

使用云端模型时，同一会话的问答、摘要及相关待办、公文和画像会按需发送给模型。「仅本机」资料不参与检索。跨会话查看原话、增删改待办前会单独确认。

开启「回复后在后台学习」后，助手会额外调用模型分析本轮问答和同会话最近两轮摘录。可在偏好设置中关闭，终端可用 `--no-extract`。未审核的建议只保留到退出应用或关闭后台学习。
