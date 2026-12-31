# 本地插件市场与 SDK

预置插件 `catalog` 在插件面板展示随包检查表以及环境变量 `R_AGENT_CATALOG_DIR` 指向的绝对目录中的 JSON 文件。该目录与可执行 Python 插件库分开维护。下面的文件可保存为 `checks.json`。

```json
{
  "api": "lookup:v1",
  "name": "checks",
  "title": "验收清单",
  "version": "1.0.0",
  "permission": "read:entries",
  "entries": {"回归": "验证正常路径和异常恢复。"}
}
```

执行 `python -m app.plugins.sdk checks.json` 验证版本与权限。重载 catalog 后在插件面板确认安装。工具名为 `catalog_checks`。空 key 返回条目名，指定 key 查询正文。包只能读自己的条目，不能发起网络请求或执行代码。包内容可能进入模型请求，安装对所有工作区生效，请核对来源。

目录最多读取前 100 个 JSON，每个最多 64 KiB。重复名称按文件名排序取首个，随包项优先。授权指纹存在本机数据库，内容变化后不会自动加载新版本。面板卸载仅撤销工具和授权，保留源文件。停用市场会撤销全部市场工具，恢复后重新核对已授权的指纹。

此权限模型仅适用于声明式查询包。原生 Python 插件仍拥有当前用户权限，只应安装可信实现。

## 可选 HTTPS 目录

源码模式下设置 `R_AGENT_CATALOG_URL` 和 `R_AGENT_CATALOG_SHA256` 后重载 catalog。前者是可信 HTTPS 清单地址，不带用户信息、查询参数或片段，后者是通过可信渠道获取的清单原始字节 SHA-256 十六进制值。默认不访问网络。清单为上述 JSON 对象组成的数组，至多 32 项、总计 256 KiB，每包 64 KiB。不跟随跳转，不接受压缩响应。随包项和本地目录优先。失败时只提供本地条目。

首次使用须在插件面板确认来源与内容版本。远程查询在临时目录启动独立 Python 进程，仅传该包条目和查询词，限制四秒。只执行项目自带的查询逻辑。禁止包声明可执行入口、文件或网络权限。此隔离仅适用于声明式数据包，未对任意 Python 代码提供操作系统级沙箱。打包版不启用远程源。

## 第三方入口策略

在开发配置中设置 `R_AGENT_PLUGIN_POLICY` 并重启生效。内置 plugin_policy 在发现器读取可执行入口前检查全局与工作区插件。未配置时默认 trusted，兼容原有授权。stdio 禁止加载第三方 Python 源文件，仍允许已信任的外部进程。isolated 同时禁止第三方 Python 和任意 stdio/MCP 命令。未知取值按 isolated 处理。普通 JSON 图声明仍可引用现有服务。策略不影响内置插件、预置插件以及应用自身的文件和命令工具。

外部命令仍以当前用户身份运行，只对可信程序使用 stdio。每个来源限 128 个工具、32 个在途请求、单帧约 4 MiB。超长响应会终止对应来源，超过 8 KiB 的无请求编号通知不保留。

## WebAssembly 纯计算插件

源码模式可选装 `python -m pip install -r requirements-wasm.txt`。将经过核对的二进制模块放在工作区之外的独立目录，用可信来源提供的 SHA-256 固定每个文件。在本机配置中设置以下变量并重启，其中 echo 对应 echo.wasm。没有授权清单时不会注册任何 WASM 工具。

```dotenv
R_AGENT_PLUGIN_POLICY=isolated
R_AGENT_WASM_DIR=D:/trusted-modules
R_AGENT_WASM_ALLOW='{"echo":"替换为完整的小写十六进制摘要"}'
```

预置 wasm_tools 每次加载校验并固定模块字节。禁用插件会撤销工具和审批登记。修改配置后重启，替换模块后重新核对摘要。工具名为 wasm_echo，调用需经应用审批。UTF-8 参数和结果上限各 16 KiB，模块上限 256 KiB，最多 16 个。模块必须导出 memory 和 `run(i32) -> i32`。从地址 0 读取指定长度的输入，将输出写回地址 0 并返回长度。示例 WAT 如下。

```wat
(module
  (memory (export "memory") 1)
  (func (export "run") (param i32) (result i32) local.get 0))
```

每次调用在独立解释器运行，不提供宿主函数或 WASI，拒绝模块导入。限制线性内存 2 MiB、燃料 200 万、等待和执行共 5 秒、同时运行两个任务。线性内存限额不包含运行时自身的内存。此机制仅用于上述 WebAssembly 模块，不能将原生 Python、MCP 或命令行程序自动放入沙箱。

### 进程和并发配额

内置 plugin_policy 按应用实例共享计数。R_AGENT_PLUGIN_PEERS 默认 16 个常驻 stdio/MCP 连接，R_AGENT_PLUGIN_TIMEOUT 将单次协议请求超时限制在默认 120 秒以内。R_AGENT_PLUGIN_CALLS 默认 16 个并发工具调用，R_AGENT_PLUGIN_SOURCE_CALLS 默认同来源 4 个。两项并发限制覆盖 stdio/MCP、WASM 工具和远程市场查询，达到上限立即拒绝，插件清单显示本次运行累计拒绝次数。配置修改后重启生效。原有审批与 WASM 限制继续生效。配额只限制宿主调度，不限制任意原生程序的 CPU、内存或派生进程。

## 离线发布与升级核对

```shell
python -m app.plugins.sdk checks.json
python -m app.plugins.sdk pack release.json checks.json
python -m app.plugins.sdk check release.json
python -m app.plugins.sdk diff previous.json release.json
```

pack 按包名排序生成目录清单，打印原始字节 SHA-256。使用支持硬链接的文件系统，输出必须是新文件。check 使用与远程下载相同的验证器并显示摘要和包数。diff 只输出增删变更的包名、版本、权限和内容摘要，能识别版本号不变的内容变更。不得使用重复字段或重复包名。

插件面板对同名但授权摘要不同的包显示待复核，允许撤销旧授权或核对后重新安装。远程包的授权摘要额外绑定来源主机，与完整清单的下载摘要不同。未取得有效包时不加载工具。

## SDK 2 开发项目

```shell
python -m app.plugins.sdk init checks
python -m app.plugins.sdk validate checks
python -m app.plugins.sdk inspect checks
python -m app.plugins.sdk test checks
python -m app.plugins.sdk dev checks
python -m app.plugins.sdk release release.json checks
```

init 只创建新目录，目录名需符合包名约束。package.json 保存兼容 lookup:v1 的包，project.json 的 sdk 为字符串 2，permissions 仅允许 read:entries。requires 按包名精确指定同批依赖版本，examples 为查询键和预期值。多个项目目录同时传入，工具检查缺失、版本不符、重名和依赖环。test 与 dev 单次离线执行包内查询示例，inspect 不输出正文。release 先检查和测试再打包。依赖用于发布前同批检查，不会在宿主自动安装其他项目。原有单文件打包、授权摘要、卸载与回滚机制保持兼容。此工具不导入第三方 Python，不运行项目脚本。
