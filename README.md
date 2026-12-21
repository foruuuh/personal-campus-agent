# Personal Campus Agent

命令行校园助手。个人资料和学习习惯保存在本地 SQLite。聊天时可以让助手查询资料、更新学习偏好，并按当天习惯计算学习时长。

## 用聊天试一次跨会话记忆

配置好模型后运行 `uv run main.py --trace`。如果已有个人设置，下面的保存操作会更新它们。想用临时数据练习，可以在同一终端先运行 `export CAMPUS_DB_PATH="$(mktemp -d)/demo.db"`，练习后用 `unset CAMPUS_DB_PATH` 恢复默认路径。

1. 输入“请记住，以后我每段专注 45 分钟，段间休息 10 分钟，最晚学到 21:00”。核对终端预览的范围和数值，输入“确认”。以本机保存回执为准，可以用 `/prefs` 核对。
2. 输入“请记住，只限今天，最晚学到 22:00”。核对日期后确认。用 `/prefs 今天` 和 `/prefs 明天` 对比，今天只覆盖了结束时间。
3. 用 `/exit` 退出，再运行 `uv run main.py --trace`。输入“按我的习惯，今天学三段要多久？”。确认共享专注和休息时长后，模型可以先查偏好再计算，结果为 135 分钟学习加 20 分钟休息，共 155 分钟。

### 个人数据如何流动

- 聊天原文会发给模型。想完全离线操作，使用 `--local` 和下方的本地命令。
- [记忆工具](app/memory/tools.py) 中的 `get_user_profile` 和 `get_study_preferences` 只返回请求的字段。程序先在终端预览，输入“确认”才会把这些值作为本次工具结果发给模型。其他输入取消，本轮不再弹出授权提示。
- `propose_preference_update` 每次提问最多提议保存一个范围。仅在本机确认后提交修改，未提及的字段保持原值。后续模型请求失败也不会撤销已提交的修改。改昵称、专业、年级或删除资料仍需本地命令。
- 工具原始结果仅在当前提问中使用。若最终回答包含个人信息，它会随最近 5 轮问答参与后续请求。`/clear` 清空本机短期对话，无法撤回已经发送的内容。
- 每次提问重新创建工具集，用户身份由本机绑定。授权共享后，本次提问后续计算的参数和结果也会在 `--trace` 中隐藏。终端仍会显示确认预览和最终回答。

无需密钥也能用临时数据库和模拟模型验证保存、重启和计算。

```bash
uv run python -m pytest -q --log-cli-level=INFO tests/test_memory_tools.py::test_restart_then_plan
```

## 先看一次数据库读写

```bash
uv run python -m app.db demo
```

演示使用虚构资料和临时文件。程序建表、写入偏好、关闭数据库、重新打开、查询两天的结果，再修改和删除演示用户。退出后会清理临时文件，不会修改你的个人数据库。

## 使用自己的本地资料

运行 `uv run main.py --local`，无需 API 密钥。首次启动会建表。每行输入一个命令，按 Enter 执行。

| 命令 | 操作 |
| --- | --- |
| `/profile 小明 计算机 2` | 创建或替换本机资料。可以使用昵称，专业和年级可分别填 `-` |
| `/profile` | 查看资料 |
| `/prefs 21:00 45 10` | 保存长期设置，最晚学到 21 点，专注 45 分钟，休息 10 分钟 |
| `/prefs 今天 22:00` | 仅修改今天的结束时间，其他字段沿用长期值 |
| `/prefs 今天`、`/prefs 明天` | 查看指定日实际生效的设置。也可以输入 `YYYY-MM-DD` |
| `/prefs` | 只看长期设置 |
| `/study 3 明天` | 按明天的专注和休息时长计算 3 段总耗时，最后一段后不加休息。只计算时长，不安排日程 |
| `/prefs 今天 reset` | 确认后删除今天的例外 |
| `/prefs reset` | 确认后删除长期设置，保留所有日期例外 |
| `/profile delete` | 确认后删除本机资料和关联偏好 |
| `/exit` | 退出。下次启动时资料仍保留 |

本地命令在普通聊天模式也可用。命令和对应查询结果不会加入聊天记录，也不会自动发给模型。普通聊天中的自由文本仍会发送给模型。用 `/clear` 只清空短期对话。

当前命令行绑定一个本地用户。首次直接设置偏好时会自动创建昵称为“我”的资料。日期按电脑本地时区计算，旧例外保留在库中，只在查询对应日期时生效。

数据库默认位置为 `~/.local/share/personal-campus-agent/campus.db`，是普通的未加密 SQLite 文件。可通过环境变量 `CAMPUS_DB_PATH` 指定其他路径。运行 `uv run python -m app.db init` 可单独初始化并查看路径。

### 代码阅读顺序

1. [表结构](app/db/models.py) 定义用户和学习偏好的一对多关系。`only_on` 为空表示长期记录，具体日期表示单日记录。两个唯一约束分别限制重复日期和重复长期记录。
2. [数据库初始化](app/db/database.py) 使用 Engine 管理连接，给每条连接开启外键检查，再通过 Base 的元数据创建缺少的表。后续若修改已有列，需要额外迁移。
3. [读写函数](app/db/profiles.py) 用 Session 查询和修改记录。`get_preferences` 逐字段合并当日和长期值，休息 0 分钟是有效设置。
4. [命令入口](main.py) 把一条本地命令放在一次事务中。正常结束时提交，出现异常时整条命令回滚。成功提交后才输出结果。

## 离线体验 Agent Loop

在项目根目录运行下面的测试。首次使用 uv 可能需要下载依赖。测试使用模拟模型和真实 Python 计算函数，无需 API 密钥。

```bash
uv run python -m pytest -q --log-cli-level=INFO tests/test_tool_calling.py::test_replan_and_remember_only_the_final_answer
```

测试模拟学生只有 120 分钟，每段专注 45 分钟，段间休息 10 分钟。第一次工具返回 155 分钟，模拟模型据此把 3 段改为 2 段。新的结果是 100 分钟，还剩 20 分钟。两次计算和一次最终回答只占一轮对话记忆。

运行全部测试用 `uv run python -m pytest -q`。

## 连接 DeepSeek

在项目根目录的 `.env` 中配置 `LLM_API_KEY`、`LLM_BASE_URL` 和 `LLM_MODEL`，字段见 `.env.example`。不要提交真实密钥。

```bash
uv run main.py --trace
```

输入一行问题后按 Enter 直接发送。空行会被忽略。用 `/clear` 清空本地对话记忆，`/exit` 退出。

> 今晚只有 120 分钟，每段学习 45 分钟，段间休息 10 分钟。请先用工具计算 3 段需要多久。如果超时，再用工具试 2 段。最后告诉我还剩几分钟。

`--trace` 按执行顺序显示每次模型请求和工具调用。下面是一段可能的输出。

```text
[Agent Loop] 第 1 次模型请求

[Tool Call] study_time
[Arguments] {"sessions":3,"focus_minutes":45,"break_minutes":10}
[Tool Result] {"study":135,"rest":20,"total":155}

[Agent Loop] 第 2 次模型请求

[Tool Call] study_time
[Arguments] {"sessions":2,"focus_minutes":45,"break_minutes":10}
[Tool Result] {"study":90,"rest":10,"total":100}

[Agent Loop] 第 3 次模型请求

校园助手：可以学两段，共 100 分钟，还剩 20 分钟。
```

新工具默认只显示名称。当前仅 `study_time` 开启 `trace_details=True`，显示通过校验的参数和计算结果。省略 `--trace` 即可隐藏执行过程。真实模型自行决定调用次数。请求会将问题、相关对话历史和本次调用的中间结果发给模型服务，可能产生费用。

## 循环如何停止

- [run_with_tools](app/tool_calling.py) 每次收到最终文本就返回。若模型提出工具调用，先校验整批调用，再逐个执行。每份结果通过 `tool_call_id` 匹配原请求。
- 默认允许 3 轮工具，每轮最多 4 次调用。用完 3 轮后，第 4 次模型请求用 `tool_choice="none"` 收尾。如果模型仍请求工具，本轮报错并停止。
- [CampusAgent.chat](app/agent.py) 只在成功时保存用户问题与最终答案。调用细节仅在本次循环内保留。命令行保留最近 5 轮成功问答，退出后清空。
