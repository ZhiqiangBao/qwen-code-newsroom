# 星期时报

《星期时报》是一个由 Qwen Code 协作编辑的中文周报项目。采编会话产出候选页，主编核对后决定发行。读者打开 GitHub Pages 首页阅读。已发行的日期版有自己的地址与配图资源。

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

在 Qwen Code 告诉主编「做 YYYY-MM-DD 期候选」。主编从这期已保存的来源摘录中选题，交取材工位核实原件，再交写稿、配图和排版工位制作候选。来源超时或只有标题时，先定位一手文件。证据不够时去掉该选题，并按[证据表格式](rules/evidence.md)更新入选稿。

Windows 也可从仓库根运行：

```powershell
.\weekly_issue.ps1 -Date YYYY-MM-DD
```

平日用 `.\weekly_issue.ps1 -CollectOnly` 给下一周一积累固定来源，选定其他刊头日期时加 `-Date`。采集程序将来源、原文链接、发表日期、采集日期和可读摘录保存在 `desk/素材/YYYY-MM-DD/资料.json`，同一网址整周只计一次。来源索引和榜单供选题使用，行情单独保存。按需要到 [来源表](desk/feeds.json) 增删入口。启用 SEC 来源前填写带机构及联络方式的 `sec_user_agent`，或设置 `SEC_USER_AGENT`；具体配置以来源表字段为准。

## Windows 定时运行

在长期保留的干净检出中操作。注册前准备 Python、Node、Qwen CLI 入口和已有写稿配置四个绝对路径。`WriterConfig` 可以指向原目录已有的本机配置。启动脚本通过文件路径读取它。

```powershell
& $node $qwenCli mcp approve desk
.\weekly_issue.ps1 -Check -PythonPath $python -NodePath $node -QwenCli $qwenCli -WriterConfig $writerConfig
.\install_weekly_task.ps1 -PythonPath $python -NodePath $node -QwenCli $qwenCli -WriterConfig $writerConfig
```

使用运行任务的账户为当前检出批准 `desk`。Qwen 将批准绑定到该目录与服务器配置。预检返回 `dependencies_ready` 后再注册。机器使用中国标准时间，两项任务都依赖注册账户的现有登录会话。

- `MondayTimesCollect` 每日 20:00 为下一刊期采集资料。在 `run.json` 查 `materials_added`（本次新增）、`materials_total`（本期累计）及 `materials_path`（资料文件）。`no_items` 表示本次无新增，`degraded` 表示找到线索但整期尚无可用正文。
- `MondayTimes` 每周一 00:00 用前七天积累的资料选题、编稿、配图并生成候选。补跑过去刊期时，选题台只读该期已存线索和行情，取材工位按入选题目核实原件。已有文件、证据与量尺回执一致的候选时，直接复用该候选。已有当期版式时，先用保存的稿件重新拼版、打包和量尺；有待修项时，主编从对应稿件或版位接手。重排沿用 `desk/版式/YYYY-MM-DD.css` 中的当期样式，无当期样式时使用通用样式。

每次运行都有独立的 `schedule/<刊期>/<运行目录>/run.json`。从中查看刊期、阶段、尝试次数和最终状态。采编期间，`saved` 随实际落盘进度更新，列出素材、稿件、图片、校样的数量，以及证据和版式是否就绪。详细输出在同目录的日志。可确认的网络故障允许 10 分钟后重试一次。整期生成共用 4 小时时间预算，预采最多 25 分钟。自动编稿正常退出、有实质进展但候选验收失败时，程序把机器返回的失败项和缺少的材料交还工位一次。仍然失败时，到 `run.json` 查看 `error` 或 `editorial_blocker`。下次运行从已经保存的素材、稿件和版式继续。跨周补跑时用 `-Date` 指定原刊期。

只有 `candidate_ready` 或 `reused` 表示有可交给主编打开的候选。打开回执中的 `index` 对应网页，核对指纹、逐稿逐图的工位回执和逐版校样，再由主编按下节终审发行。

## 核准发行

主编打开候选 `index.html` 和逐版导出图。先确认 [发行验收](rules/acceptance.md)中的自动检查通过，再逐篇核对稿件、逐版核对桌面校样及 320 像素预览，填写本期 `终审.json`。修改候选后，使用新指纹重新验收。

已确认候选后才在仓库根执行以下命令，用真实日期和完整指纹替换占位符。

```powershell
python 更新首页.py --date YYYY-MM-DD --approve CANDIDATE_FINGERPRINT --final-review "desk/版面/YYYY-MM-DD/终审.json"
```

发行成功后打开 `docs/index.html`，核对日期和图片。 `docs/YYYY-MM-DD.html` 是该期归档。只提交本期已验收页面及其引用资源，通过仓库的 main 交付约定发布。候选过期、证据已变或任何硬伤尚存时，保留现行首页。

采编文件的存放位置见 [编辑台目录](rules/desk-map.md)。
