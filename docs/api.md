# HTTP 与 SSE 接口参考

所有非流式接口统一使用 `Result` 包装返回：`{"code": 0, "message": "...", "data": ...}`（`code=0` 表示成功）。异常由两处兜底：流式请求在 `builtin/protocol` 编码层补一帧 `error` + `done`；非流式请求由 `app/web/handler/` 捕获并返回异常原文。

---

## 对话接口（`/chat`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/chat/stream` | 发起一轮对话（SSE 流） |
| `POST` | `/chat/resume` | 带着用户选择从 `interrupt` 处继续执行（SSE 流） |
| `POST` | `/chat/abandon` | 放弃当前待确认或清理悬空调用，让卡住的会话重新可发消息 |
| `POST` | `/chat/skill` | 调用指定技能（等价 `/skill:<名字>`，SSE 流）；技能名不存在时流内回 `error` |
| `POST` | `/chat/compact` | 主动压缩上下文（等价 `/compact`）；跳过阈值与冷却，检查点原消息一条不删 |
| `GET` | `/chat/history?thread_id=...` | 读取历史消息、挂起中的待确认项与压缩分界 |
| `GET` | `/chat/threads?limit=50` | 列出既有会话（按最近更新倒序），并附带 `default_workspace` |
| `DELETE` | `/chat/threads/{thread_id}` | 硬删除会话（检查点 + 运行记录和文件快照 + 索引 + 归属绑定；不删工作区沙箱授权），幂等 |
| `PUT` | `/chat/workspace` | 将新会话绑定到指定工作区（仅用户可控，agent 不可改） |
| `GET` | `/chat/browse?path=...` | 浏览服务器目录以挑选工作区（**不受沙箱约束**，暴露公网前需先加鉴权） |
| `GET` | `/chat/skills?workspace=...` | 列出工作区可用技能元数据（**不依赖模型**，未配 Key 也可列出） |

### 运行记录与文件决策

| 方法 | 路径 | 查询参数或 JSON 字段 |
| --- | --- | --- |
| GET | `/chat/runs` | `thread_id`，返回 `runs`、`evaluation`、`guidance` |
| GET | `/chat/runs/diff` | `thread_id`、`run_id`，按文件返回结构化差异 |
| POST | `/chat/runs/files` | `thread_id`、`run_id`、`action` 取 `accept` 或 `undo`，可选相对路径 `path`，省略时处理所有未决文件 |
| POST | `/chat/runs/branch` | `thread_id`、`run_id`、`worktree`（默认 false），返回新会话 ID 和工作区 |
| POST | `/chat/runs/guidance` | `thread_id`、布尔值 `enable`，采用或撤销当下的会话建议 |
| POST | `/chat/runs/skill` | `thread_id`，把已采用的当前建议写入手动技能，返回名称和路径 |

`run_id` 取自 `runs[].id`。文件变动、工作树基准和存储限制见[运行记录与工作区工具](运行记录与工作区工具.md)。

### 关键请求体示例

* **`POST /chat/stream`**

  ```json
  {"message": "你好", "thread_id": "可选，不传则自动新建", "route": "auto"}
  ```

  `route` 可选 `auto`、`main`、`fast` 或 `deep`，默认自动选择。

* **`POST /chat/resume`**（`thread_id` 必须与中断时一致）

  ```json
  {"thread_id": "demo", "value": "确认"}
  ```

  > 若待确认节点因结构变更已不在当前图中，会明确返回 `结构已变更：待确认的操作所在节点不在当前运行图里`，此时直接发新消息或调用 `/chat/abandon` 即可继续。

* **`POST /chat/abandon`**

  ```json
  {"thread_id": "demo"}
  ```

  清理挂起的 `interrupt` 或悬空 `tool_calls` 并重算索引 `pending` 标记，返回 `{"abandoned": N}`（`0` 表示原本未卡住）。

---

## SSE 事件协议

流式接口响应 `Content-Type: text/event-stream`，每帧 `data` 形如 `{"type": "<EventType>", "data": {...}}`（定义见 [events.py](../app/harness/events.py)）：

| `type` | 含义与关键字段 |
| --- | --- |
| `thread` | 会话握手，携带 `thread_id`，**必为第一帧** |
| `text_delta` | 模型增量文本 `text`，客户端顺序拼接即得完整回复 |
| `tool_start` | 工具开始调用：`id`、`name`、`args` |
| `tool_end` | 工具结束：`id`、`ok`、`result` / `error`、`diff`（`edit` 与单文件 `edit_many` 会携带结构化差异）；工具抛异常时也会补发 `ok=false` |
| `interrupt` | 需人工确认：`id`、`prompt`、`options`。**多调用中断逐个弹出，同一节点可能复用同一 `id`，前端不要按 `id` 去重**；收到 `interrupt` 时未收尾的工具卡片应标记为“未完成” |
| `compact` | 上下文已压缩：`tokens_before`、`tokens_after`、`summary`、`count`（检查点原文未删，前端可在此插一条可展开摘要的分隔线） |
| `message_end` | 本轮消息结束：`message_id`、`finish_reason`、`usage`（`input_tokens`、`output_tokens`、`cached_tokens`） |
| `graph_updated` | 图结构相对该会话上次运行发生变更：`version`、`structure_hash`、`base`、`mermaid` |
| `toolset_updated` | 工具能力集发生变更：`tools`（最新工具名列表） |
| `plugin_failed` | 插件节点异常已收口跳过：`fragment`、`node`、`error`（连续失败达 3 次自动熔断摘出） |
| `error` | 出错帧：`code`、`message` |
| `done` | 流结束标记，**必为最后一帧** |

前端实现约定：对未知 `type` 和未知字段**静默忽略**，后端新增非破坏事件类型不会影响已上线前端。

### 结构化文件差异（`ToolDiff`）

`edit` 与单文件 `edit_many` 通过 `ToolMessage.artifact` 输出结构化差异（不进入模型提示词，随 `tool_end.diff` 实时推送并存入检查点供历史回放）：

| 字段 | 含义 |
| --- | --- |
| `additions` / `deletions` | 新增 / 删除行数 |
| `lines[].kind` | `ctx`（上下文）/ `del`（删除）/ `add`（新增）/ `skip`（折叠的未变化段） |
| `lines[].old` / `lines[].new` | 旧文件 / 新文件行号 |
| `lines[].count` | 仅 `skip` 行：折叠的未变化行数 |
| `truncated` / `omitted` | 差异过大被截断时为 `true`，`omitted` 标明省略行数 |

---

## 插件管理接口（`/plugins`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/plugins?workspace=...` | 返回两级插件库目录及全部插件清单（`name` / `source` / `file` / `state` / `reason`），与 `inspect_graph` 工具同源 |
| `POST` | `/plugins/enable` | 启用 / 停用（切换 `_` 文件名前缀，工作区库同步更新 `plugins.json` 信任清单；对“待批准”点启用即完成批准） |
| `POST` | `/plugins/reload` | 强制重新加载指定插件文件（适用于修改未触发刷新或失败后重试） |
| `POST` | `/plugins/remove` | 撤信任并删除库中插件文件（仅接受文件名，拒绝路径穿越） |

> 内置插件在清单中标为 `source: "内置"`，只列不动；结构类变更仍在**下一个回合边界**生效，能力类（工具/资产）装载即生效。

---

## 停止一轮 & 排队行为

* **停止一轮 = 断开 SSE 流**：客户端中止连接后，服务端在独立收尾任务里补全索引并给未取得结果的工具调用写回 `已中断` 的 `ToolMessage`，确保会话不会因悬空 `tool_calls` 报 400 而坏死。
* **运行中发消息 = 排队**：当前轮次或待确认卡片未处理完时，新消息暂存并在结束后自动发出。

---

## 命令行验证（curl）

```bash
# payload.json: {"message":"你好"}
curl -N -sS -X POST http://127.0.0.1:8000/chat/stream \
  -H "Content-Type: application/json" \
  --data-binary @payload.json
```

> **Windows 提示**：避免使用 MSYS2 自带的 `curl`（对 `@文件名` 处理异常），优先调用 `C:\Windows\System32\curl.exe`；PowerShell 5.1 下使用 `--data-binary @payload.json` 而不是内联 JSON，以免引号被吞。
