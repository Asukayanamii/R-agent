/* ============================================================
   插件面板

   后端把三个动作的返回值都做成"新清单 + 一句人话"（见 web/api/plugins.py），
   所以这里**不推断状态**：拿到返回就把面板重画一遍，界面上不会有第二种真相。

   两条外来约定：
   1. 状态是中文或大写英文混着的（`ACTIVE` / `PENDING` / `FAILED` 来自内核 fiber，
      `待批准` / `已停用` 来自插件库的报告），都按"未知状态就用中性色"兜底。
   2. `source` 用中文（内置 / 全局 / 工作区），`where` 用英文（global / workspace）——
      接口的分工如此，转换只在这里做一次。

   内置插件只列不动：它们是装配的一部分（缺了启动就失败），要改组合得改装配清单。
   ============================================================ */
const plPanel = document.getElementById("pluginPanel");
const plList = document.getElementById("plList");
const plLibs = document.getElementById("plLibs");
const plMsg = document.getElementById("plMsg");
const plCount = document.getElementById("plCount");
const plWs = document.getElementById("plWs");
const pluginBtn = document.getElementById("pluginBtn");

const PL_STATE = {
  ACTIVE: { text: "已启用", color: "var(--ok)" },
  PENDING: { text: "缺服务", color: "var(--warn)" },
  FAILED: { text: "装载失败", color: "var(--danger)" },
  "待批准": { text: "待批准", color: "var(--warn)" },
  "已停用": { text: "已停用", color: "var(--text-faint)" },
  "已启用": { text: "已启用", color: "var(--ok)" },
};
const PL_WHERE = { "全局": "global", "工作区": "workspace" };

/* 面板这一刻对应的清单（含它用的工作区）：动作都按这份走，避免中途换了工作区，
   头部显示一个目录、动作却打到另一个目录上。 */
let pluginData = null;
let pluginWs = "";
let pluginBusy = false;

function plSay(text, isError = false) {
  plMsg.textContent = text || "";
  plMsg.classList.toggle("show", Boolean(text));
  plMsg.classList.toggle("err", Boolean(text) && isError);
}

async function pluginFetch(path, init) {
  const res = await fetch(path, init);
  let body = null;
  try { body = await res.json(); } catch { /* 非 JSON（网关 502 之类）下面统一报 */ }
  // 失败走的是全局异常出口：HTTP 500 + {code, message}，message 是异常原文（"库里没有这个文件"）
  if (!res.ok) throw new Error((body && body.message) || `HTTP ${res.status}`);
  // 与 /chat/* 一致的信封：{code, message, data}；数据在 data 里（裸形状也认，免得下次改回来又炸）
  const data = body && body.data ? body.data : body;
  if (!data || !Array.isArray(data.plugins)) throw new Error("返回的清单读不出来");
  return data;
}

function pluginAction(path, payload) {
  pluginBusy = true;
  renderPlugins();   // 先把按钮按下去，挡住连点
  plSay("正在执行…");
  pluginFetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  })
    .then((body) => {
      // 动作的返回就是新清单：原地刷新，不整页重载（页面上还有正在看的会话）
      pluginData = body;
      plSay(body.message || "完成");
      pluginBusy = false;
      renderPlugins();
    })
    .catch((err) => {
      pluginBusy = false;
      renderPlugins();
      plSay(`操作失败：${err.message || err}`, true);
    });
}

async function pluginToggle(row) {
  const where = PL_WHERE[row.source];
  if (!where) return;
  // 「待批准」点启用 = 批准它（第一次使用的入口），所以这两个状态共用同一个按钮
  const enabled = row.state === "待批准" || row.state === "已停用";
  const workspace = pluginWs;
  if (enabled && row.file.endsWith(".plugin.json")) {
    const ok = await confirmDialog({
      title: "信任并启动本地程序",
      bodyHtml: `启用 <b>${escapeHtml(row.file)}</b> 会以当前用户权限运行声明中的程序。` +
        "它可以访问工作区以外的文件。启用前请核对启动命令和脚本来源。" +
        '<br><span class="sub">后续重载可能再次启动程序。模型调用其工具时仍需单独确认。</span>',
      okText: "信任并启用",
    });
    if (!ok || workspace !== pluginWs) return;
  }
  pluginAction("/plugins/enable", {
    where,
    workspace: pluginWs,
    file: row.file,
    enabled,
  });
}

function pluginReload(row) {
  const where = PL_WHERE[row.source];
  if (!where) return;
  pluginAction("/plugins/reload", { where, workspace: pluginWs, file: row.file });
}

async function pluginRemove(row) {
  const where = PL_WHERE[row.source];
  if (!where) return;

  const ok = await confirmDialog({
    title: "删除插件文件",
    bodyHtml:
      `会从${row.source}库里删掉 <b>${escapeHtml(row.file)}</b>（${escapeHtml(row.name)}），无法恢复。` +
      '<br><span class="sub">停用（加 <code>_</code> 前缀）能让它不再生效，文件还在——' +
      "只想让它别跑的话用那个。删掉之后要回来，得再放一个同名文件，工作区库还要重新批准一次。</span>",
    okText: "删除",
  });
  if (!ok) return;
  pluginAction("/plugins/remove", { where, workspace: pluginWs, file: row.file });
}

function pluginRow(row) {
  const box = el("div", "pl-row");
  const name = el("span", "pname", row.name || row.file || "?");
  name.title = row.file || row.name;
  box.appendChild(name);
  box.appendChild(el("span", "psrc", row.source || "?"));

  const look = PL_STATE[row.state] || { text: row.state || "未知", color: "var(--text-dim)" };
  const state = el("span", "pstate", look.text);
  state.style.color = look.color;
  state.title = row.state || "";
  box.appendChild(state);

  const why = el("span", "pwhy", row.reason || "");
  why.title = row.reason || "";
  box.appendChild(why);

  const acts = el("div", "pacts");
  // 内置插件没有 file，也不在管理范围：不给动作，免得点了必然失败
  if (row.catalog) {
    const install = row.state !== "ACTIVE";
    const label = install ? (row.changed ? "复核并安装" : "安装") : "卸载";
    const button = el("button", "", label);
    button.disabled = pluginBusy;
    button.onclick = async () => {
      const ok = await confirmDialog({
        title: label + "查询包",
        bodyHtml: escapeHtml(row.source + " · " + row.reason) + "<br>本次授权摘要 " + escapeHtml(row.revision) + (row.changed ? "<br>原授权摘要 " + escapeHtml(row.previous_revision) : "") + "<br>工具对全部工作区可用。查询结果可能进入模型请求，请确认来源可信。",
        okText: label
      });
      if (ok) pluginAction("/plugins/catalog", {name:row.catalog, revision:row.revision, install, confirm:true, workspace:pluginWs});
    };
    acts.appendChild(button);
    if (row.changed) {
      const revoke = el("button", "", "撤销旧授权");
      revoke.disabled = pluginBusy;
      revoke.onclick = async () => {
        if (await confirmDialog({title:"撤销旧授权", bodyHtml:escapeHtml(row.catalog + " · " + row.previous_revision), okText:"撤销"}))
          pluginAction("/plugins/catalog", {name:row.catalog, revision:row.revision, install:false, confirm:true, workspace:pluginWs});
      };
      acts.appendChild(revoke);
    }
  } else if (row.preset && !row.locked) {
    const active = row.state === "ACTIVE";
    for (const [label, action] of [[active ? "停用" : "启用", active ? "disable" : "enable"], ["重载", "reload"]]) {
      const button = el("button", "", label);
      button.disabled = pluginBusy;
      button.title = "本次运行生效，依赖 " + (row.requires.join(", ") || "无");
      button.onclick = () => pluginAction("/plugins/preset", {name:row.preset, action, workspace:pluginWs});
      acts.appendChild(button);
    }
  } else if (PL_WHERE[row.source] && row.file) {
    const toggle = el("button", "", row.state === "已停用" || row.state === "待批准" ? "启用" : "停用");
    toggle.title = row.state === "待批准" ? "批准并启用它" : "";
    if (row.file.endsWith(".plugin.json")) {
      name.title += " · 外部程序";
      if (toggle.textContent === "启用") toggle.title = "信任此声明并运行本地程序";
    }
    toggle.disabled = pluginBusy;
    toggle.onclick = () => pluginToggle(row);
    acts.appendChild(toggle);

    const reload = el("button", "", "重读");
    reload.title = "改了不生效，或上次装载失败时用";
    reload.disabled = pluginBusy;
    reload.onclick = () => pluginReload(row);
    acts.appendChild(reload);

    const del = el("button", "danger", "删除");
    del.disabled = pluginBusy;
    del.onclick = () => pluginRemove(row);
    acts.appendChild(del);
  } else {
    acts.appendChild(el("span", "pwhy", "装配的一部分"));
  }
  box.appendChild(acts);
  return box;
}

function renderPlugins() {
  const data = pluginData;
  plList.innerHTML = "";
  plLibs.innerHTML = "";

  if (!data) {
    plCount.textContent = "";
    plList.appendChild(el("div", "pl-empty", "正在读取…"));
    return;
  }
  if (data.enabled === false && !data.plugins.length) {
    plCount.textContent = "";
    plList.appendChild(
      el("div", "pl-empty", "插件库未启用（PLUGINS_ENABLED=0）：这里只有内置插件。"),
    );
    return;
  }

  const rows = data.plugins || [];
  const active = rows.filter((r) => r.state === "ACTIVE" || r.state === "已启用").length;
  plCount.textContent = `${rows.length} 个 · 生效 ${active}`;
  plWs.textContent = pluginWs || "（未绑定工作区：只看全局库）";
  plWs.title = pluginWs || "";

  const libs = data.libraries || {};
  for (const [label, path] of Object.entries(libs)) {
    const line = el("div", null, `${label}库：${path || "不可用"}`);
    line.title = path || "";
    plLibs.appendChild(line);
  }

  if (!rows.length) {
    plList.appendChild(el("div", "pl-empty", "这个工作区还没有插件。"));
    return;
  }
  for (const row of rows) plList.appendChild(pluginRow(row));
}

async function openPluginPanel() {
  pluginWs = activeWorkspace();
  pluginData = null;
  plSay("");
  plPanel.classList.add("open");
  renderPlugins();
  pluginBusy = false;
  try {
    pluginData = await pluginFetch(`/plugins?workspace=${encodeURIComponent(pluginWs)}`);
    renderPlugins();
  } catch (err) {
    pluginData = null;
    renderPlugins();
    plSay(`读取插件清单失败：${err.message || err}`, true);
  }
}

function closePluginPanel() {
  plPanel.classList.remove("open");
  plSay("");
}

pluginBtn.onclick = () => {
  if (plPanel.classList.contains("open")) closePluginPanel();
  else openPluginPanel();
};
document.getElementById("plClose").onclick = () => closePluginPanel();
document.getElementById("plRefresh").onclick = () => openPluginPanel();
