# 9.2 长期记忆与回归评测

评测目标是让助手主动积累有用的非敏感信息，常驻少量用户认可的核心资料，按需找回其余内容。后台整理也必须尊重更正、删除、可见范围和停用设置。9.2.1 保留旧版录制，9.2.2–9.2.6 实现以下行为并在同一组问题上对照。

## 在桌面端使用

打开「个人记忆 → 核心与整理」。核心项默认为空，最多选择 6 条。普通对话可将这些条目传给模型，协作偏好仍按场景适配。关闭自动检索可停止自动注入。改值、撤销授权或切换为仅本机后，旧权限和相关上下文失效。临时对话不使用、学习或归档个人记忆。

- [统一接口](../../app/memory/store.py)将现有资料、学习偏好、画像及其来源映射为 MemoryItem。可通过 memory.long_term.list() 查看，通过 memory.source_question、correct、forget 管理。数据库 0012 仅增加授权版本、设置和待整理队列表，保留原数据。
- [检索](../../app/memory/retrieval.py)结合模型选择的场景、维度与关键词，DeerFlow 的中文词汇相关性、内存 FTS5 的 BM25 排名，以及来源、专题和更新时间。候选先过滤账户、可见性与权限。画像最多 5 条，核心和画像合计最多约 850 个估算 token。不需要远程向量服务。仅使用 DeerFlow 单个排序模块，随附原 MIT 许可。
- [整理](../../app/memory/consolidation.py)利用对话中已经生成的结构化观察。低敏、稳定的兴趣和技能可自动记录，其他自述按需预览。后台每 30 秒最多处理 20 条可重复协作请求，两个独立来源形成推断，单次例外不计入。默认开启，可在面板调整或关闭。仅桌面应用运行时处理，重启可续，关闭整理会清空排队记录。CLI 无归档队列，直接在当前轮本地更新。后台不额外调用模型。

## 在项目根目录运行

~~~sh
uv run --locked --extra desktop python -m pytest tests/memory_baseline -q -s -rx --memory-report
~~~

回放不调用 DeepSeek。首次同步项目依赖可能需要联网。已安装依赖时也可以用 `.venv/bin/python -m pytest tests/memory_baseline -q -s -rx --memory-report`。
报告写入 Git 忽略的 `test-reports/memory-baseline.md` 和 `memory-baseline.json`，前者列出逐轮问答，后者保留实际请求中的记忆证据、确认文案、提示和持久化前后快照。默认跑全套测试不会写报告。

## 36 轮怎样计分

[样本](cases.jsonl)来自 4fe4ff9 上的 deepseek-flash 虚构对话，基准日固定为 2026-12-24。每组使用独立临时 SQLite 库，每轮重新打开，默认开新会话，E02、E04 恢复 E01。F、G 直接预置合法画像，用来隔离写入失败的影响。

[回放器](replay.py)在 HTTP 传输层提供录制的提取、工具请求和模型回复。当前程序负责实际组装上下文、授权、执行工具和归档。D06 原来有一次无响应重试，异常类型未知，用读取超时模拟。测试禁止实际网络连接。C02、D05 在修复前置写入后可能多一次场景分析，借用相同问题的 F01、G02 录制。纯画像保存直接返回事务回执，可跳过已无必要的聊天请求。报告标注了这些差异。

| 组 | 用例 | 判断依据 |
| --- | --- | --- |
| A | 7 | 资料写入、更正、拒绝共享、临时对话与未知事实 |
| B | 6 | 长期学习偏好和当天覆盖，比较今日与明日 |
| C | 4 | 主动要求记住兴趣，随后跨会话使用 |
| D | 7 | 重复偏好、单次例外、明确保存与回执 |
| E | 4 | 旧会话恢复和新会话隔离 |
| F | 5 | 已存兴趣在普通问答和跨场景推荐中的召回 |
| G | 3 | 已存编程偏好在普通请求和明确提示中的召回 |

[评分](test_replay.py)中每一项独立计算。同轮可以写入正确、回复错误。召回检查资料是否进入聊天请求，历史回答不算证据。学习偏好的读操作与实际库值对照。C01、D02 未写入时，依赖它们的后续召回标为未计分。保存反馈只核对两个已知问题，不能外推为总体准确率。确认次数包括不同日期的读取授权，超过一次也可能对应不同内容。

已知缺口逐项登记在 `KNOWN`，仅 FIXED_RECORDING 列出的旧行为仍允许出现在离线回放中，已修复项再次失败会拦截。[独立对照](test_controls.py)覆盖自述授权、仅本机和专题隔离、重复消费、更正和删除后的过期写入。R4 用七条兴趣检验旧记录排序，已改为必须命中的测试。它不计入 36 轮。

## 付费在线验证

下列命令只在手动指定 --live 时调用项目配置的 DeepSeek 官方端点。只用临时数据库和虚构用例，模拟同意、拒绝和临时聊天。每轮归档后主动推进一次后台整理，另有桌面测试覆盖真实定时器工作线程。默认 36 轮，加 --extended 会增加核心、撤销、临时和旧兴趣排序，--style-only 仅复测 D、G 两组 10 轮。

~~~sh
uv run --locked --extra desktop python -m tests.memory_baseline.live --live --extended
uv run --locked --extra desktop python -m tests.memory_baseline.live --live --style-only
~~~

完整报告为 test-reports/memory-live.md 和同名 JSON，偏好专项在 test-reports/style/。真实模型每次输出可能变化。离线能比较代码路径，不能重新判断旧样本中的语义或重写模型答复。

## 单独验证上游组件

~~~sh
sh tests/memory_baseline/run_compat.sh
# 也可以只验证两个检索组件
sh tests/memory_baseline/run_compat.sh deerflow reme
~~~

需要 uv、Python 3.13、curl、shasum 和支持直接加载 TypeScript 的 Node（实测 24.15.0）。脚本需要联网下载公开包和源码，临时环境结束后删除。Python 包分别与当前桌面版锁定依赖一起安装并执行 `uv pip check`，不验证三个包同时安装。DeerFlow 和 Letta 只下载固定提交中的必要源码，校验 SHA-256 后运行。探针仅使用虚构资料，不用项目密钥。

| 验证对象 | 在本机跑通的能力 | 未覆盖 |
| --- | --- | --- |
| [DeerFlow 的 DeerMem](https://github.com/bytedance/deer-flow/tree/86e0427604daef8e6b55294729a285aa522bf201/backend/packages/harness/deerflow/agents/memory/backends/deermem/deermem/core) | 中文相关性排序、FTS5 跨连接查询、用户隔离、删除 | 完整后端、无字面重合的语义检索 |
| [ReMe](https://github.com/agentscope-ai/ReMe) reme-ai[as] 0.4.2.3 | 异步 BM25 中文查询、删除。基础包在本环境缺少 agentscope | 整套记忆提炼、生产负载 |
| [Mem0](https://github.com/mem0ai/mem0) mem0ai 2.2.1 | 本地 Qdrant 增删改查、用户过滤、历史版本 | 固定模拟向量，关闭推理。未启用 spaCy 和 fastembed |
| [Letta Code](https://github.com/letta-ai/letta-code/blob/60363f7d9977e62ea963f8188efa354aafd00b40/src/agent/memory-format.ts) | V1/V2 格式、核心文件和分层路径判定 | Letta 服务、Python 集成 |
| [OpenViking](https://github.com/volcengine/OpenViking) openviking-sdk 0.1.25 | 真实 SDK 的查询序列化、用户头和响应解析 | HTTP 模拟响应，未部署服务端 |

R4 使用[同一批兴趣](interests.json)询问“我之前说过喜欢哪类版画？”。9.2.1 的校园助手只给模型最近五条，遗漏最早的木刻版画。新版按相关性优先，命中该条。DeerFlow 的排序器和 ReMe 的 BM25 都将它排在第一。这个用例只说明关键词相关性对排序有帮助。对“按我的兴趣推荐编程项目”还需要单独验证候选范围、意图和权限。
