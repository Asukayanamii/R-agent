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
