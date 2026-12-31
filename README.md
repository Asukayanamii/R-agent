# R-agent

基于 **LangGraph**（执行图）与内联 **Cordis**（装配图）架构的可扩展 Agent 后端与桌面 / Web 调试平台。FastAPI 提供 SSE 流式接口，事件协议与图结构解耦，支持工作区级插件热插拔、Agent 自改图与批量原子化工具调用。

> **设计定位**：由上游 [my_agent](https://github.com/Asukayanamii/my_agent) 演进而来，现已将插件内核（`app/kernel/`）、图装配与版本管理（`app/harness/`）及 **内置插件**完整落地——一切核心能力（骨架、协议、工具箱、模型、重试、存储、沙箱、压缩、审批、前端等）均以同级插件形态装配。

---

## 核心特性

* **[运行记录与工作区工具](docs/运行记录与工作区工具.md)** 支持按步骤查看模型与工具耗时、缓存用量、文件差异，接受或撤销内置文件改动，从已完成的回合新建分支。Git 摘要、符号定位、校验和并行审查可组合使用。
* **长会话存储优化** 默认折叠未挂载的空锚点，按增量记录消息并定期保存快照。运行 `python -m benchmarks.turns --compare` 可在临时库中复现对照。

* **执行图 × 装配图分离**：LangGraph 负责状态通道、检查点与 `interrupt`/`resume`；Cordis 内核负责依赖注入（`inject`）、契约校验（`provides`/`requires`）与可逆生命周期（卸载即撤销）。
* **5 锚点固定骨架 + 回合边界热切换**：图骨架由 `builtin/loop` 声明（`stamp → [entry] → compact → [pre_model] → agent → [post_model] → tools / finish`），插件片段挂在锚点上并在**下一个回合边界**原子换图，进行中的回合不受影响；节点连炸 3 次自动熔断摘出。
* **两级插件库与 Agent 自改图**：支持全局库（装载即信任）与工作区库（首次需人工确认持久化到 `.r-agent/plugins.json`），支持 `.json` 纯声明片段与 `.py` 可编程插件，1 秒内容指纹热重载（`.py` 服务重载自动标记重合成）；Agent 可通过 `inspect_graph`、`add_fragment`、`install_plugin`（写前自动 AST 静态预检）自主扩展能力。
* **低往返原子工具 + 并行执行**：内置 8 个文件/命令工具 + `builtin/atomic_tools`（`read_many`、`edit_many`、`apply_patch`）将多次读写压缩为单轮模型往返；同轮多工具异步并发、`grep`/`find` 工作线程防阻塞、出口自动密钥遮蔽、编辑工具返回结构化行级 `diff`。
* **工程级上下文压缩与分类重试**：头+摘要+尾三段式无损视图压缩（检查点保留完整历史），配合错误分类指数退避重试与流停顿看门狗。
* **工作区沙箱与多前端资产路由**：权限边界按工作区隔离（禁区硬阻断 + 越界弹确认卡 + `bash` 独立提示）；支持 `ctx.assets.mount` 动态挂载多套前端，Web 与 PyInstaller 桌面端共用界面，支持插件可视化管理面板。

---

## 快速开始

### 1. 环境与依赖

* **Python 3.13**（Windows / Linux / macOS 均可）

```bash
# 方式 A：conda
conda env create -f environment.yml
conda activate r-agent

# 方式 B：已有环境或 venv
pip install -r requirements.txt
# 如需运行桌面窗口模式，额外安装：
pip install -r requirements-desktop.txt
```

### 2. 配置环境变量

```bash
cp .env.example .env
```

在 `.env` 中填入 `LLM_API_KEY`（默认走 OpenAI 兼容协议，支持 DeepSeek / 百炼 / Ollama 等，详细参数见下方「环境变量」表）。

### 3. 启动服务或桌面端

```bash
# Web 服务模式（开发调试推荐）
python -m uvicorn app.main:app --reload --port 8000
```

* 调试前端：<http://127.0.0.1:8000/ui>
* OpenAPI 接口文档：<http://127.0.0.1:8000/docs>

```bash
# 桌面窗口模式（需从项目根目录启动，自动分配端口）
python run_desktop.py
```

---

[自主创造与进化](docs/自主创造与进化.md) 介绍能力发现与扩展方式。

## 工程任务

[工程工作台与验证](docs/工程工作台与验证.md) 介绍任务拆解、影响分析、回归验证、工作树协作和任务模板。可在任务中心复用模板，按步骤确认派发。停用 `workflows` 后仍可使用普通后台任务。

## 架构与内置插件

```
START → stamp → [entry] → compact → [pre_model] → agent → [post_model]
                                                            ├─(有 tool_calls)→ tools → [post_tools] → compact
                                                            └─(无 tool_calls)→ [finish] → END
```

> 默认导出的结构图见 [docs/graph.mmd](docs/graph.mmd)（由 `python -m app.harness` 生成），深度内核机制与契约设计见 [docs/插件内核设计.md](docs/插件内核设计.md)。

### 内置插件（`app/plugins/builtin/`）

| 类别 | 插件 | 职责 |
| --- | --- | --- |
| **必需（可替换，不可停用）** | `loop` | 声明执行图骨架、5 个入站锚点与出站接缝契约 |
| | `protocol` | 将内核事件映射与编码为 SSE 流（`error`/`done` 唯一出口） |
| | `toolbox` | 工具注册表与能力快照（运行期增删工具即时生效，卸载还原被顶替工具） |
| | `model` | 提供 `model` 与带 `max_tokens` 上限的 `summary_model` 适配器 |
| | `retry` | 模型调用错误分类、指数退避重试与吐字探针 |
| | `store` | SQLite 检查点（`AsyncSqliteSaver`）、会话索引、工作区归属、运行记录与图版本审计表 |
| | `tasks` | 本地任务队列、开发流程、审查、费用台账和变更通知 |
| **可选（可停用/卸载）** | `atomic_tools` | 批量工具 `read_many`、`edit_many`、`apply_patch`（最多 40 条/批，减少模型往返） |
| | `project` | 工作区 Git 摘要、符号索引、校验流程和并行只读审查 |
| | `graph_tools` | 自改图工具：`inspect_graph`、`add_fragment`、`install_plugin`（含写前预检） |
| | `compaction` | 头+摘要+尾三段式自动压缩节点（及 `/compact` 手动触发） |
| | `context` | 按工作区注入 `AGENTS.md` / `CLAUDE.md` 与技能索引 |
| | `skillbook` | 内置教学技能库（如 `r-agent-plugins`），装载即加入沙箱受信只读根 |
| | `sandbox` | 定义沙箱默认策略（绝对禁区列表与受信只读根） |
| | `approvals` | 可配置的工具人工确认名单（默认空，配置即即时生效） |
| | `exporters` | 将内核结构化日志与状态变更观测导出到系统日志 |
| | `webui` | 挂载 `/ui` 单页调试前端（含会话分组、diff 渲染、确认卡与插件管理面板） |

---

## 核心机制概览

### 两级插件库与热重载

* **全局库**（`PLUGINS_DIR`，默认 `~/.r-agent/plugins`）中的 `.py`、`.json` 和 `.plugin.json` 放入即信任并装载。
* **[外部插件与 MCP](docs/出进程插件设计.md)** 支持本地 stdio 工具。加载 `.plugin.json` 会启动声明的程序，每次工具执行另需确认。只加载可信程序。
* **工作区库**（`<工作区>/.r-agent/plugins/`，需开启 `PLUGINS_WORKSPACE=1`）：按会话工作区隔离；所有文件必须出现在 `<工作区>/.r-agent/plugins.json` 的 `trusted` 清单中才会被装载（该清单在沙箱中为硬阻断区，Agent 不可自行修改）。
* **热重载与生效时机**：`PLUGIN_WATCH=1` 时每秒按内容指纹轮询；工具与静态资产装载即生效，图片段变更在**下一个回合边界**换图；修改提供服务的 `.py` 插件后会自动标记结构失效并在下一回合边界重合成，无需手动碰 `.json`。
* **前端管理面板**：点击调试页面顶部「插件」按钮，可直接查看全量插件状态（`ACTIVE` / `PENDING` / `FAILED` / `待批准` / `已停用`），并执行启用/批准、停用、重载与删除操作。

### 工具与沙箱

* **基础工具**：`read`、`write`、`edit`、`ls`、`find`、`grep`、`bash`、`get_current_time`，配合 `read_many`、`edit_many`、`apply_patch` 与自改图工具，单次输出上限为 `50KB / 2000 行`（截断必明示丢弃量）。
* **差异与遮蔽**：`edit` 和单文件 `edit_many` 通过 `ToolMessage.artifact` 输出结构化差异供界面渲染（不占提示词）；所有工具出口统一过密钥遮蔽（按环境变量名 `*_KEY` / `*_TOKEN` / `*_SECRET` 等脱敏）。
* **路径沙箱**：工作区内直接放行；`SKILLS_DIR` 等受信只读根允许只读；`.env`、`*.pem`、`*.key`、`*id_rsa*`、`.git/`、`data/` 属于硬阻断禁区（永不提示）；越界访问弹出 4 选项确认卡（拒绝 / 本次运行 / 本工作区 / 全局记住）。*注：`bash` 工作目录固定为工作区根，但进程内沙箱不限制 shell 内部跳转。*

### 技能（Skills）与项目约定（AGENTS.md）

* **技能（渐进披露）**：在 `<工作区>/.r-agent/skills/` 或 `~/.r-agent/skills/` 下放置 `<技能名>/SKILL.md`（带 `name` 与 `description` frontmatter）。仅索引常驻系统提示词，正文由模型按需 `read`；支持 `/skills` 查看清单与 `/skill:<名字> [参数]` 手动调用。
* **项目约定**：按**全局 `~/.r-agent/AGENTS.md` → 祖先链（至 `.git` 止）→ 工作区根**顺序由外到内注入系统提示词，同目录优先级为 `AGENTS.override.md` → `AGENTS.md` → `CLAUDE.md`。

---

## 环境变量配置

> 压缩、上下文注入、模型与重试等旋钮由各自插件通过 `Config` schema 声明；下列环境变量（见 [.env.example](.env.example)）作为默认值来源，配置优先级为：**系统环境变量 > `~/.r-agent/.env` > 安装/项目目录 `.env` > 代码默认值**。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LLM_API_KEY` | 无 | **必填**：未配置时对话接口直接报错（会话列表、历史、浏览目录、技能列表照常可用） |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容端点（百炼、Ollama 等直接替换此项） |
| `LLM_MODEL` | `deepseek-chat` | 主对话模型名称 |
| `LLM_REASONING_EFFORT` | 空 | 推理模型思考强度（`low` / `medium` / `high` / `none`）；留空不传该字段，觉得推理型模型调小工具太慢可设为 `low` |
| `LLM_CONTEXT_WINDOW` | `64000` | 模型上下文窗口大小（tokens），决定压缩触发线；若端到端未命中前缀缓存，不建议设过大 |
| `LLM_STREAM_CHUNK_TIMEOUT` | `300` | 流式停顿看门狗（秒），连续超时未收到新分片则中断并重试；`0`/`off` 关闭 |
| `COMPACT_ENABLED` | `1` | `0` 关闭自动压缩（`/compact` 手动压缩仍可用） |
| `COMPACT_AT` | `0.8` | 自动压缩触发比例（`窗口 × COMPACT_AT`） |
| `COMPACT_KEEP_TOKENS` | `20000` | 压缩时保留的最近原文预算（tokens） |
| `COMPACT_MODEL` | 空 | 摘要模型名称，留空跟随 `LLM_MODEL`（可填轻量模型提速降本） |
| `SQLITE_PATH` | `./data/checkpoints.db` | SQLite 落盘路径（打包后默认 `~/.r-agent/data/checkpoints.db`）；留空仅存内存 |
| `AGENT_STUB` | `0` | 置 `1` 启用复读+模拟工具桩实现（无 Key 时调试前端交互用） |
| `LOG_LEVEL` | `INFO` | 日志级别：`ERROR` / `WARNING` / `INFO` / `DEBUG`（作用于 `app.*`） |
| `SKILLS_ENABLED` | `1` | `0` 关闭技能索引注入与受信只读根 |
| `SKILLS_DIR` | `~/.r-agent/skills` | 全局技能库目录 |
| `AGENTS_MD_ENABLED` | `1` | `0` 关闭 `AGENTS.md` / `CLAUDE.md` 注入 |
| `AGENTS_ANCESTORS` | `1` | `0` 只读全局与工作区根，不向上遍历祖先目录 |
| `PLUGINS_ENABLED` | `1` | `0` 不扫描两级外部插件库。随包预置插件另由 `R_AGENT_DISABLE_PRESETS` 控制 |
| `PLUGINS_DIR` | `~/.r-agent/plugins` | 全局插件库目录 |
| `PLUGINS_WORKSPACE` | `0` | `1` 开启按工作区隔离的插件库（需 `plugins.json` 授权） |
| `PLUGIN_WATCH` | `1` | `1` 开启内容指纹热重载轮询；`0` 仅启动时扫描一次 |
| `PLUGIN_AUTHOR_INSTALL` | `0` | `1` 允许 Agent 通过 `install_plugin` 写 `.py` 插件（仍需过人工确认卡） |
| `GRAPH_VERSIONS_KEEP` | `4` | 每个作用域保留的历史图版本数（LRU 回收） |

---

## 接口与调试

完整的请求/响应示例、SSE 事件字段、`ToolDiff` 结构、`/chat/abandon` 卡死恢复机制及 `curl` 调试命令见 **[docs/api.md](docs/api.md)**。

常用快捷入口：
* **流式对话**：`POST /chat/stream`、`POST /chat/resume`、`POST /chat/skill`
* **状态与管理**：`POST /chat/abandon`、`POST /chat/compact`、`GET /chat/history`、`GET /chat/threads`、`GET /plugins`
* **前端斜杠命令**：`/skills`、`/skill:<名字> [参数]`、`/compact`

---

## 分层架构与扩展

**目录顺序即依赖方向**，并由 [tests/test_layout.py](tests/test_layout.py) 在测试期强制校验跨层 import：

```text
app/
  kernel/     L0 通用插件内核   内联 Cordis 内核（零 app.* 依赖，可整体迁出）
  harness/    L1 图装配层       片段契约、合成器、版本账本、合成报告、动态资产表、事件词汇表
  agent/      L2 执行运行时     节点、LangGraphRunner、工具集、沙箱、压缩、技能与约定发现
  plugins/    L3 插件层         builtin/ 内置插件、presets/ 预置插件和两级插件发现器
  web/        L4 Web 宿主       api（表现）→ service（业务）→ handler（非流式异常出口）
  common/     L0 共享叶子       config / exceptions / models（零 app.* 内部依赖）
  main.py / desktop.py / container.py   应用入口与装配根
```

| 想扩展什么 | 改哪里 |
| --- | --- |
| 新增内置工具 | 在 [app/agent/tools/](app/agent/tools/__init__.py) 添加模块并注册到 `TOOLS` |
| 加一条图内链（免写代码） | 往插件库放入 `.json` 片段声明（工作区库需授权），下一回合边界生效 |
| 加可编程插件 / 工具 / 额外前端 | 往插件库放入 `.py`（导出 `plugin = {"apply": apply, "name": "..."}`）；或让 Agent 用 `install_plugin` 提交 |
| 加技能或项目约定 | 写入 `.r-agent/skills/<名>/SKILL.md` 或 `AGENTS.md`，无需改代码 |
| 加需人工确认的工具 | 给 `builtin/approvals` 配置传入 `{"required": ["bash"]}` |
| 替换存储 / 模型 / 执行器 / 前端 | 替换对应插件（提供同契约服务或挂载 `/ui` 静态资产），或实现 [AgentRunner](app/agent/runner.py) |

---

## 打包（PyInstaller）

```bash
pip install pyinstaller
pyinstaller --clean --noconfirm packaging/r-agent.spec
```

产物位于 `dist/r-agent/`：
* `r-agent.exe`：启动桌面窗口（需已安装 `requirements-desktop.txt`）
* `r-agent.exe --serve [--port 8123]`：仅运行后端服务

打包形态下安装目录只读，可写数据（`~/.r-agent/{plugins,skills,data,.env}`）默认全部落盘至用户目录；启动日志前两行会直接打印 5 处实际解析路径与生效的模型/压缩配置。

---

## 开发测试与文档导航

```bash
pytest -q
```

* **[docs/api.md](docs/api.md)**：HTTP 接口、SSE 事件协议、结构化 Diff 与 `curl` 调试参考
* **[docs/插件内核设计.md](docs/插件内核设计.md)**：插件内核、片段合成、熔断、版本租约与阶段演进的完整设计文档
* **[SKILL.md](app/plugins/builtin/skillbook/skills/r-agent-plugins/SKILL.md)**：给开发者与 Agent 使用的 R-agent 插件编写与排查速查手册

### 后续演进方向

1. **System-1 轻量路由**：引入分类/打分专用模型承担部分节点路由与风险分级，低置信度再升级主模型或人工确认。
2. **自改进与在线评估**：基于每轮执行与路由结果评估，自动微调工具选择、参数与提示词策略。

---

## 开源协议

本项目基于 **[MIT License](LICENSE)** 开源。

### 长会话和开发工作流

顶栏的「运行记录」提供任务用量、按文件撤销、存储管理与策略评估。「任务中心」管理预约任务、项目记忆和独立工作树。可以在干净的本地 Git 仓库并行开发多个目标。GitHub 发布默认关闭，开启后仍须逐步确认测试、提交和合并。配置与使用限制见[运行记录与工作区工具](docs/运行记录与工作区工具.md)。

### 内置与预置插件

会话存储、运行记录和历史索引由 `builtin/store` 提供。可选功能放在 `app/plugins/presets/`，在 `app/plugins/preset_loader.py` 登记，使用与其他插件相同的注册和卸载机制。可删除单个预置模块，或在启动前用 `R_AGENT_DISABLE_PRESETS=context_manager` 停用，多个名字用逗号分开，`*` 全部停用。自行替换时先禁用旧实现，再由插件提供同一服务。
`preset/context_manager` 注册 `context_manage` 工具和异步 `context_projector(turn, messages, cut) -> (messages, hint)` 服务。停用后继续使用原生自动压缩与历史记录。

| 预置插件 | 启用时的附加功能 |
| --- | --- |
| `context_manager` | Agent 自主管理片段，仅改变模型输入视图 |
| `memory_vectors` | 当前会话候选的本地字符 TF-IDF 余弦检索，可独立停用，使用 `python -m benchmarks.memory --vectors` 评测 |
| `memory_search` | 会话内双向引用与本地词项关联检索 |
| `team_planner` | 工作树目标依赖、接口约定与建议路径重叠提示 |
| `failover` | 显式配置的无输出故障切换 |
| `automation` | 逐流程授权的自动验证、修复与发布 |
| `schedule` | 有限次数的后台任务，审批仍需手动处理 |
| `wasm_tools` | 可选的第三方 WebAssembly 纯计算工具，需单独安装 `requirements-wasm.txt` 并固定模块摘要 |
| `catalog` | [本地查询包市场与声明式 SDK](docs/插件开发SDK.md) |
| `knowledge` | 工作区知识检索与来源定位 |
| `syntax` | 可选的 JS/TS 语法树解析，依赖见 `requirements-syntax.txt` |
| `experiments` | 运行结果统计和合成策略对照 |

详见[运行记录与工作区工具](docs/运行记录与工作区工具.md)。内置 `builtin/preset_manager` 按白名单装配插件。在插件面板可临时启停或重载，重启后按配置恢复。配置禁用的插件不能通过面板开启。切换限于空闲时，旧实现保留到新模块读取成功，装配不合约时恢复原实现。源码下重读模块，打包后没有源码时重建插件实例。仅使用可信的随包代码。新实现通过 `inject` 声明依赖，`CONTRACT_VERSION` 默认 1，服务方法与工具清单见 `app/plugins/preset_loader.py`。

### 源码开发与真实模型回归

`builtin/model` 另支持源码专用连接。在 Git 忽略的项目 `.env` 中同时配置 `R_AGENT_DEV_BASE_URL`、`R_AGENT_DEV_MODEL` 和 `R_AGENT_DEV_API_KEY`。仅接受 `https://api.deepseek.com` 或其 `/v1` 路径。启动进程已有任一 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL` 时沿用正常配置优先级。未设置时，完整开发连接优先于常规文件配置。打包版忽略这一开发连接。

常规测试使用临时数据与本地模型。需要真实接口时单独运行 `python -m benchmarks.deepseek`，需安装 `context_manager` 模块和完整开发连接。该命令最多发出三次计费请求，仅使用合成消息与内存数据库，验证压缩后调用工具回读原文及结构化缺陷审查，独立于应用内预算。不要把凭据写入命令、测试样本、文档或提交。
