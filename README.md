# 星期时报

《星期时报》是一个由 Qwen Code 协作编辑的中文周报项目。采编工位制作候选，独立终审通过后自动发行并回查。读者打开 GitHub Pages 首页阅读。已发行的日期版有自己的地址与配图资源。

## 准备编辑台

- 在仓库根目录打开 Qwen Code。让 `python` 指向安装了 `mcp` 和 `pillow` 的 Python 环境。导出版面需要 Windows 上的 Microsoft Edge。
- 按本机环境配置 `.qwen/tools/writer.json`。它不进入 Git。 `endpoints` 为空时写稿会明确报错。
- 重启 Qwen Code，确认能看到 `desk` 工具。主编归纳出处，取材工位可按线索定位原件。首次配置先看 [主编规程](rules/editor.md)。

写稿服务用 OpenAI 兼容的 `/v1`。可沿用本机已运行的 llama.cpp。需要为分析指定更强的模型时，给对应端点设置 `"roles": ["analysis"]`。普通稿使用无角色或带 `ordinary` 的端点。认证通过 `api_key_env` 指定的本机环境变量提供。

```json
{
  "endpoints": [
    {"base_url": "http://127.0.0.1:8080", "model": "本机实际模型名", "roles": ["ordinary"]}
  ]
}
```

## 做一期候选

在 Qwen Code 告诉主编「做 YYYY-MM-DD 期候选」。主编从这期已保存的来源摘录中选题，交取材工位核实原件，再交写稿、配图和排版工位制作候选。来源超时或只有标题时，先定位一手文件。证据不够时补证或更换已核选题，并按[证据表格式](rules/evidence.md)更新入选稿。故障及接续办法见[处理策略](rules/处理策略.md)。

Windows 也可从仓库根运行：

```powershell
.\weekly_issue.ps1 -Date YYYY-MM-DD
```

平日用 `.\weekly_issue.ps1 -CollectOnly` 给下一周一积累固定来源，选定其他刊头日期时加 `-Date`。采集程序将来源、原文链接、发表日期、采集日期和可读摘录保存在 `desk/素材/YYYY-MM-DD/资料.json`，同一网址整周只计一次。来源索引和榜单供选题使用，行情单独保存。按需要到 [来源表](desk/feeds.json) 增删入口。启用 SEC 来源前填写带机构及联络方式的 `sec_user_agent`，或设置 `SEC_USER_AGENT`；具体配置以来源表字段为准。

## Windows 定时运行

在长期保留的干净检出中操作。注册前准备 Python、Node、Qwen CLI 入口和已有写稿配置四个绝对路径。`WriterConfig` 可以指向原目录已有的本机配置。启动脚本通过文件路径读取它。

Qwen 将本地编辑台授权绑定到运行目录及 `desk` 的具体配置。更新该服务配置后，从实际运行目录重新执行下面的批准与 `-Check` 两步。预检回读 Qwen 的连接状态；运行记录出现 `qwen_desk=connected` 后，采编工位即可使用编辑台。已有定时任务沿用原触发时间。

```powershell
& $node $qwenCli mcp approve desk
.\weekly_issue.ps1 -Check -PythonPath $python -NodePath $node -QwenCli $qwenCli -WriterConfig $writerConfig
.\install_weekly_task.ps1 -PythonPath $python -NodePath $node -QwenCli $qwenCli -WriterConfig $writerConfig
```

使用运行任务的账户为当前检出批准 `desk`。Qwen 将批准绑定到该目录与服务器配置。预检返回 `dependencies_ready` 后再注册。机器使用中国标准时间，两项任务都依赖注册账户的现有登录会话。

- `MondayTimesCollect` 每日 20:00 为下一刊期采集资料。在 `run.json` 查 `materials_added`（本次新增）、`materials_total`（本期累计）及 `materials_path`（资料文件）。`no_items` 表示本次无新增，`degraded` 表示找到线索但整期尚无可用正文。
- `MondayTimes` 每周一 00:00 用前七天积累的资料选题、编稿、配图并生成候选。补跑过去刊期时，选题台只读该期已存线索和行情，取材工位按入选题目核实原件。已有文件、证据与量尺回执一致的候选时，直接复用该候选。已有当期版式时，先用保存的稿件重新拼版、打包和量尺；有待修项时，主编从对应稿件或版位接手。重排沿用 `desk/版式/YYYY-MM-DD.css` 中的当期样式，无当期样式时使用通用样式。

每次运行都有独立的 `schedule/<刊期>/<运行目录>/run.json`，记录刊期、阶段、状态和已保存进度，详细输出在同目录日志。受阻时 `deferred` 和 `error` 说明原因，待接续信息保存在 `schedule/<刊期>/candidate-pending.json`；后续周期继续处理。跨周补跑可用 `-Date` 指定原刊期。采集待办使用 `collect-pending.json`。

`candidate_ready` 或 `reused` 表示有可打开的候选，不表示已发行。独立终审工位核对同指纹回执及实际逐版校样，自动投递并回查 GitHub 和桌面日报；两处均正确才算交付。问题按[处理策略](rules/处理策略.md)接续。

## 核准发行

独立终审工位打开候选 `index.html` 和逐版导出图。先确认 [发行验收](rules/acceptance.md)中的自动检查通过，再逐篇核对稿件、逐版核对桌面校样及 320 像素预览，根据实际检查填写本期 `终审.json`。修改候选后，使用新指纹重新验收。

手动更新本地首页时，在仓库根执行以下命令，用真实日期和完整指纹替换占位符：

```powershell
python 更新首页.py --date YYYY-MM-DD --approve CANDIDATE_FINGERPRINT --final-review "desk/版面/YYYY-MM-DD/终审.json"
```

该命令只更新本地首页；完整自动交付由 `delivery.deliver(root, stamp, fingerprint)` 完成。GitHub Pages 从 `main` 的 `/docs` 发布。桌面「星期时报」快捷方式调用 `今日新闻/打开最新.vbs`，按文件名打开该目录最新的 `YYYY-MM-DD.html`。程序先写各版引用的资源，再核对线上首页、日期归档和快捷方式所选文件。`outcome=delivered` 且 `github`、`desktop` 两处均确认正确才算交付。投递失败只补投已验收成品。候选过期、证据已变或有硬伤时保留现行首页。

采编文件的存放位置见 [编辑台目录](rules/desk-map.md)。
