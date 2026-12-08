# 固定监控的自动逐场工作流

## 目标与一次配置

在固定房间持久监控基础上，通过 `session_workflow` 自动完成每场看板的建立、周期更新和离线收尾。规范房间 ID 与北京时间 `live_start` 标识同一场直播；每场拥有独立私有目录和随机 URL，同场重启沿用原 URL，新场生成新 URL。正常运行无需逐场执行 `init`。代码交付本身不表示目标机器已经配置或启用。

在现有 Automation 配置的 `rooms`、`notification_command` 旁增加 `session_workflow`。未配置或 `enabled:false` 时不启用。以下均为虚构示例；实际主播、站点映射、邮箱与机器路径仅留私有配置。

```json
{
  "rooms": {
    "123456": {
      "label": "示例主播",
      "intro": "欢迎听歌",
      "local_only": false,
      "notification_command": ["/PRIVATE/notify-adapter"],
      "followup_rules": {"blind_gift_names": ["示例盲盒"]}
    }
  },
  "notification_command": [
    "/PRIVATE/monitor/.venv/bin/python", "-m",
    "bilibili_live_monitor.broadcast_email", "--env-file", "/PRIVATE/notify.env"
  ],
  "session_workflow": {
    "enabled": true,
    "workspace_root": "/PRIVATE/sessions",
    "opencode_python": "/PRIVATE/opencode/.venv/bin/python",
    "opencode_cwd": "/PRIVATE/opencode",
    "opencode_project": "/PRIVATE/workspace",
    "model": "provider/model",
    "final_model": "provider/final-model",
    "api": "http://127.0.0.1:8765",
    "launcher": "http://127.0.0.1:7997",
    "max_hours": 12,
    "seal_seconds": 300,
    "finish_timeout": 21600,
    "final_review_batches": 40,
    "finalize_parallel": true,
    "final_concurrency": 10,
    "final_subagent": "general",
    "publish": {
      "default": {"remote": "HOST:/share/", "url": "https://example.org/share/"},
      "rooms": {
        "123456": {"remote": "HOST:/artist/", "url": "https://artist.example/s/"}
      }
    }
  }
}
```

`publish.default` 是其他房间的发布前缀，`publish.rooms` 覆盖指定房间；各场随机路径追加在这些前缀下。`workspace_root`、两个 OpenCode 目录和解释器均为绝对路径；虚拟环境解释器不要解析符号链接。`max_hours` 默认及上限为12；封口等待默认300秒，收尾预算默认21600秒，终审最多40批。`followup_rules` 沿用[实时看板](live-share.md)中的字段与含义。

监控与 Launcher 使用已安装本版本包的解释器。Automation 自动启动以下单场子进程，并按 label 检查、恢复；不为每场另建 cron，也不在已有单场工作区额外运行旧发布器：

```bash
python -m bilibili_live_monitor.session_runner --config /PRIVATE/sessions/SESSION/config.json
```

## 新增监控房间的汇总验收

用户要求新增监控房间并期望自动产出逐场汇总时，不能仅凭录音增长或页面返回 HTTP 200 就宣称完成。不得把基础录制请求自动扩大为 AI 分析、远端发布、邮件、欢迎或观众 CRM 授权；按用户明确目标或已授权本机 profile 确定采集与本地汇总范围，外发保持独立授权。

1. **核对主播身份、房号映射与内容模式**：先核实主播身份及短号、正式号。支持分离房号的运行版本中，实际采集、存储、ASR 与录制用 `room_id`（如 `123456`），平台查播与恢复用 `platform_room_id`，不要将两者强行统一。candidate、automation、逐场 config、`recording_root`（如 `/PRIVATE/recordings/123456`）和 gateway 入口须正向对应同一房间，不盲目建立两个活动场，旧别名不盲删。`rooms.<id>.content_mode` 默认 `music`，启用歌曲与唱聊内容分析；`talk` 没有直播内容 AI 和歌曲终审，保留 ASR、程序统计与杂谈离线收尾。歌杂应设为 `music`，不因标题看起来像聊天就猜 `talk`。不明确时先核对房间公开分区、简介与已有资料，仍不明确则如实标待确认，不静默选 `talk` 并称汇总已接好。

2. **在现有实例动态加房**：先更新并原子保存 `AUTOMATION_CONFIG`，调用 `POST /api/automation/reload`；再导入 candidate；最后 `PUT` 完整 fixed policy，保留已有名单配置，加入新房并提高 `target_rooms`（不超过 `MAX_ROOMS`）。不为容量以内的新增重启采集。gateway 启动时读映射，更新主页映射需按实际入口重载，不代表采集需重启。

3. **核对工作流运行态与自然开播初始化**：确认 `session_workflow.enabled` 为 `true`，核对本机现有运行版本、`workspace_root`、模型路由及 `final_model`、录制策略、本地/远端和通知边界；磁盘配置不等于 owner 实际加载。等自然开播初始化后，核对本场 config 的 `room_id`、`platform_room_id`（如该版本支持）、`workflow_key`、`content_mode`、music 模式 `ai_enabled` 及 `recording_root`。若接入时已在播，直接核对已初始化的本场，不等待下一场。

4. **守住当前场迁移边界**：已有 talk 场切 music，房间默认值只影响未来新场，reload 不会给当前或已完成场自动补音乐分析。当前场或历史场补跑要另做有边界迁移：保留原 key/URL、cutoff、原音频、离线 ASR 与历史修订，检查现有写入者与锁，复用已完成 ASR，走正常终审，不手改 completed、不清账本强投。已有补跑回执时先核验，不盲目重跑一次性迁移。

5. **逐级验收，按实际阶段汇报**：配置就绪、直播实际验收、下播最终验收分开记录。离线未开播只能说配置就绪待首次自然开播，直播阶段不能声称已验收下播闭环。直播中核对录音与已启用 ASR 的实际增长、music 已启用且实际有内容复核（未到首周期则说明等待）、`/api/automation` 中的 `workflow_errors` 与单场 `workflow.json` / `health.json`，并按已授权策略核对页面与主页映射。

下播完成需要对应模式的终审完成证据与实际最终页内容一致：music 核对歌曲/唱聊分段与已登记歌名来源，talk 核对离线转写及相应完成结果。有真实内容才期待登记歌曲，不强制每场有歌，不能为验收编造歌曲。completed、has_result、HTTP 200 只代表流程或页面存在，不证明内容正确；区分统计汇总和内容汇总。不承诺固定几分钟完成，封口、ASR、终审有真实等待。

通知为空或 `local_only` 不等于汇总关闭；不发试邮件，不为验收创建新 cron 或模拟真开播，观察已有调度即可。验收证据留私有 `.local/`，真实房间、会话及机器路径不进入公开文档。

## 观众当前备忘与下播更新

观众当前备忘（Audience CRM）按房间与观众 UID 聚合已完成场次记录，程序负责计数与金额汇总，指定查证 agent 负责生成带逐字引用的当前备忘；私有原始证据保留在本地，公开构建只输出最小投影。

### 配置文件与隐私边界

每位主播使用独立配置文件、独立输出目录和独立随机 URL。随机 URL 仅用于路径隔离，不充当鉴权机制。配置文件放在 `.local/` 下（如 `.local/example-crm.json`），主要字段包括：

- 基础与输出配置：`room_id`、`scope`、`secret`、`label`、`workspace`、`output_dir`、`home_url`。其中 `secret` 用于生成公开 HMAC ID，使用私有随机密钥，不提交入库。
- 数据源配置：`database` 与 `sessions_root`，可选接入 `legacy_sessions` 与 `analysis_files`。

公开仓库只保留通用代码与合成测试，真实资料、私有配置与原始逐字证据全部留在 `.local/`。

### 分步生成与语义核验

首次建档或按场次补跑时，按冻结输入、模型生成与核查、接纳、构建四步执行：

```bash
# 1. 只读扫描已完成场次，冻结按人拆分的 input/result/plan/instructions
python -m bilibili_live_monitor.audience_crm prepare --config .local/example-crm.json

# 2. 校验单个观众的生成结果结构与引用锚点
python -m bilibili_live_monitor.audience_crm validate \
  --config .local/example-crm.json \
  --run .local/example-run \
  --result .local/example-run/example.result.json

# 3. 全量任务通过后接纳并切换 current，拒绝旧完成结果回退新版本
python -m bilibili_live_monitor.audience_crm finish \
  --config .local/example-crm.json \
  --run .local/example-run

# 4. 根据当前有效状态执行本地静态构建，不触发远端发布
python -m bilibili_live_monitor.audience_crm build --config .local/example-crm.json
```

在 `prepare` 与 `finish` 之间，针对 `plan.tasks` 中每个任务的 `input` 与 `result` 路径，调用指定 agent 生成备忘（运行前须实核底层模型映射），并发上限为 10。自动收尾读取 CRM 配置的 `author_agent`；未指定时，整场查证模式默认 `grok`，旧局部模式保留 `ollama_glm_5_3_flash`。可选 `coordinator_model`（`provider/model`）仅覆盖 CRM 总协调模型，不改变直播采集或原场终审配置。指定 agent 不可用时报告阻塞，不静默切换。

设置 `author_agent: "cursor_grok_cli"` 时，OpenCode保留指定总协调模型，按人查证改由本机Launcher托管的Cursor CLI执行，固定`grok-4.7-high`、最多十并发、单片45分钟；此值是执行后端标识，不是OpenCode task名称。总协调按`plan.tasks`列表位置以`000`起编号，调用`python -m bilibili_live_monitor.cursor_finalize start --config SESSION_CONFIG --kind audience_finalize --shard 000`。单片只写候选，总协调语义审核后将`start`改为`accept`，程序按原CRM规则核对身份、版本与真实引文后转正；明确失败且确认无旧写入者才用`retry`，最多两次、优先同CLI session且模型不变。`reused=true`保留原结果；旧结果无CLI回执时记录`legacy_result`，不伪造Cursor成功。全部实际退出并验收后仍由总协调执行原`audience_crm finish`，不把JSON合法当作查证完成。

`validate` 通过仅代表 JSON 结构与引用字段合法，不代表语义通过。接纳前核对本人归属、ASR 近音、跨场履约、原唱与主播演唱的区别，以及公开引用的必要性。局部召回没有后续记录，不等于承诺未兑现；同一入团送歌与具体点歌按同一履约链处理。

### 终审分片路由与打码弹幕实名叠加

可用 `final_subagent: "grok_build_cli"` 或 CRM 的 `author_agent: "grok_build_cli"` 选择 xAI Grok Build CLI。执行机器须已通过 `grok login` 登录，并确认 `grok models` 列出 `grok-4.7`。程序显式请求该模型，不继承 `XAI_API_KEY`；仅接受 CLI 正常退出、终态 `end_turn`、实际模型 `grok-4.7-build` 且候选存在的分片，随后仍须进行语义审核与 `accept`。总协调模型仍独立配置。既有分片入口及回执目录名保持兼容；已冻结场次或批次不随默认值重新派发。

音乐与杂谈终审默认使用 OpenCode 原生 `final_subagent`（如 `"general"`）配合 `final_model`（如 `"qwen38/qwen3.8-27b"` 或 `"ollama-cloud/glm-5.3-flash"`）直接通过 `task` 分片写出 `NNN.result.json` 并执行 `finish`，无需依赖 Cursor CLI。也可设置 `final_subagent: "cursor_cli_grok"`，通过本机 Launcher 托管 Cursor CLI 分片：分片固定使用 `grok-4.7-high`，总协调由显式 `final_model: "provider/model"` 独立选择，不继承实时 `model`；必须启用 `finalize_parallel`，并发上限为十，总协调审核候选并执行 `accept` 后继续合并、来源登记与完成验收。热加载默认值只影响后续初始化的场次，已有场次保留其冻结配置。

切换终审路由用 `bili-live final-model`：`show --config <automation.json>` 查看配置文件里的默认路由、未收尾场次在磁盘上绑定的路由和待执行的切换任务，它反映的是磁盘状态，不证明实例内存中的当前值；`set --config <automation.json> --model <provider/model> --subagent <agent>` 立即切换；`schedule` 用 `--at <带时区的ISO时间>` 经本机 Launcher 定时执行同一条 `set`，子进程显式带上当前代码的 `PYTHONPATH`，排程本身不写回执；`rollback` 按最近一次 `set` 的回执恢复默认路由，并还原其中已改写、仍符合迁移条件且仍处于该次路由的场次，写入前逐场复查；进度记在回执同目录的 `rollback.json`，默认路由恢复后中断，再次运行会接着处理剩余场次。回执不属于同一份配置、已经回滚过，或当前默认路由已被改成别的值时拒绝回滚。

原生并行分片可为 `set` 或 `schedule` 增加 `--executor-model <provider/model>`，独立于 `--model` 核对分片模型。该参数断言 `--subagent` 已注册的模型，不修改 agent 定义；即使使用 `--no-canary`，注册模型不符也拒绝切换。定时任务在实际切换时再次校验。

音乐和杂谈终审可将 `--subagent` 设为 `antigravity_cli_hydrogen`，分片模型固定为 `gemini-4-hydrogen-high`。预检从 `agy models` 核对模型，仍需显式指定总协调 `--model` 并启用并行。每次由 Launcher 启动单片 worker，把分片输入和指令放入新隔离目录，核对退出码、`SUCCESS`、CLI 模型解析日志和候选文件后才交给总协调审核。`agy` 的 JSON 终态没有服务端实际模型字段。观众终审不使用此后端。只切换新场次，切入此后端时拒绝 `--migrate-live`，已有场次保留原路由和运行版本。

`set` 先用 `reload_plan` 预演服务端校验，再做预检：原生 agent 路由核对目标 OpenCode 服务的 `/agent`，默认再跑一次 canary，由总协调以目标模型派一个只读 `task` 子任务读取标记文件，只认目标 agent 的那次已完成 `task`，沿它的子会话 id 核对子会话模型（取 `/agent` 登记的模型，未登记模型时按继承总协调模型处理）和对标记文件的读取，并要求父会话返回标记内容的那条消息使用目标模型、`task` 总共只调用一次；标记文件名与内容各用一个随机值，提示词里只有路径。`cursor_cli_grok` 与 `grok_build_cli` 两个 CLI 分片后端只核对 Launcher、`finalize_parallel` 和对应 CLI 的登录或安装，不探测总协调模型。canary 只回复属于本次父子会话树的权限请求，父会话只放行第一次 `task`，子会话只放行读取标记文件，其他会话的请求不处理；结束时中止并删除临时会话，清理失败按未通过处理。预检通过后写前复读配置，只合并两个路由键，保留预检期间的其他更新，然后备份、原子写入并 `POST /api/automation/reload`。4xx 视为明确拒绝，5xx、超时、断连、响应异常或响应的房间集合与配置不符（说明这份配置不是该实例启动时读取的那份）都视为结果未知：一律先恢复原文件再记账，结果未知时再 reload 一次，让实例重新读到恢复后的文件，第二次 reload 的结果记在回执的 `reconverge` 字段，需要时人工核对。预检、canary 或预演校验不通过时不改动配置。

默认只影响之后初始化的场次；`--migrate-live` 额外改写处于 `created`、`live`、`offline_asr`、`offline_review` 阶段、尚未创建终审会话且未冻结分片计划的场次 `config.json`，写前逐场复读，目标为 CLI 分片后端而该场未启用 `finalize_parallel` 时跳过。迁移与回滚都在写入前逐场复查，已提交终审或已冻结计划的场次不会被改写；与 runner 之间没有共同的锁，复查与写入之间仍有毫秒级窗口，极小概率下 runner 恰好在此窗口内提交终审，原生路由的分片由总协调按冻结计划派发，不受影响，CLI 分片后端在启动分片时会读取场次配置，所以 CLI 分片后端之间的切换应避开场次刚下播、即将提交终审的时段。以 `show` 读到的磁盘状态为准。每次 `set` 在配置文件同目录的 `final_model_switches/` 留回执，回执指针按配置文件名区分。`--dry-run` 对 `set` 和 `rollback` 只预演，不写配置、不 reload、不发 canary，但仍会访问 `/agent` 或 Launcher；对 `schedule` 只返回将要提交的载荷，同样会做预检。`--no-canary` 跳过真实模型调用。

`session_workflow` 支持可选配置 `warehouse_database: "/PRIVATE/live_warehouse.sqlite3"`（透传至单场 `config.json`）。生成 `talk_finalize` 与 `session_finalize` 的纠错旁证 `danmaku` 时，若弹幕昵称为未登录采集的打码格式（如 `某***`，不含 `神秘人`），程序自动只读构建本场 `raw_events` 明文身份池并按需只读查询数仓 `dim_users` / `dim_user_faces`，将解出的真实昵称填入分片输入供同音字纠错引用，不修改源库 `monitor.sqlite3`。

### 整场文件式查证（可选）

观众 CRM 配置支持可选字段 `agentic_sources: true`（默认关闭）。开启后，程序继续负责房间与观众 UID 隔离、互动与礼物计数、整场来源冻结、引用逐字校验和版本原子接纳；每位观众的 `.input.json` 保留本人互动记录、既有备忘与 `source_manifest` 路径。本房间各场次的整场转写（包含原稿、有效校正版与在线对照稿）、同期互动事件、歌曲时间线及已存歌词作为共享私有文件写入运行目录 `sources/`，由清单统一索引。具备文件读取工具的查证 agent 自主按需查阅整场文件，不再局限于观众发言前 3 分钟、后 2 分钟的候选窗口。观众输入、共享来源与生成 prompt 摘要共同纳入版本计算，prompt 或来源变化后不会复用旧结果。加载与冻结阶段核对房间及场次身份；`validate` 与 `finish` 对冻结来源做只读校验，遇到文件缺失或字节变化直接报错，不补写缺失文件。

在现有私有 CRM 配置中增加：

```json
{
  "agentic_sources": true,
  "legacy_sessions": [
    {
      "id": "session-example-1",
      "room_id": "123456",
      "label": "示例历史场次",
      "url": "https://artist.example/s/live-example-1/",
      "start": "2026-11-01T12:00:00Z",
      "end": "2026-11-01T15:00:00Z",
      "evidence_workspace": "/PRIVATE/sessions/session-example-1",
      "offline_transcript": "/PRIVATE/sessions/session-example-1/offline.jsonl"
    }
  ]
}
```

历史场次可按实际情况提供 `evidence_workspace` 与 `offline_transcript`；不要覆盖原有 `legacy_sessions` 列表。命令行仍沿用 `prepare`、`validate`、`finish`、`build` 四个入口。已有 `.result.json` 通过结构与引用校验只代表格式及锚点合法，不代表语义已审阅；更新查证规则后须实际重跑核验。启用该模式时，先选取真实小样本生成并完成独立 review，确认口径后再推全量；试跑期间可暂停外部周期调度，暂停操作不修改原直播录制与通知账本。

普通点歌查证优先对照既有歌曲时间线、已存歌词与原始 ASR，先确认目标曲目在后续是否实际出现。主播慢读弹幕或点歌队列等待属于正常延迟，不能据此认作拒绝，也不要求每次都有口头接单或点名；同曲多人点歌或主播明显自行选歌等冲突线索并存时，保留归属不确定。普通点歌后续出现对应曲目且归属合理即可记为已响应，现场演唱与播放未区分不等于未响应；只有观众明确提出亲唱、学会后补唱或完整演唱时，才按对应承诺条件核对。单纯提到歌名不算歌曲出现，歌曲表未收录也不证明未播；歌词文件与依据该歌词修过的 ASR 同源，不能当作相互独立的双证据。两首证据强度或归属确定度不同的曲目不合并为同一个 `fulfilled` 条目；剩余未知如实记录，不转化为主播必做补唱。公开页面只输出简短结论和必要引用，原始转写与共享来源文件不公开。

### 下播自动更新与独立观察器

存在两种下播更新接入方式，命令行不设独立的 `publish` 子命令：

1. **逐场 Finalize 联动**：在逐场配置中设置 `audience_crm_config` 路径，或在 `session_workflow` 设置的 `audience_crm` 下按房间映射配置。CRM 配置的 `publish_on_finalize` 为显式发布开关，开启时需确保 `remote` 与 `url` 匹配部署范围。
2. **独立 `audience_watch` 观察器**：在不重启常驻采集进程时，可单独运行观察器扫描新完成的场次：

```bash
python -m bilibili_live_monitor.audience_watch --config .local/example-watch.json
```

观察器配置包含 `workspace`、`targets`（每项含 `config` 绝对 CRM 配置路径与 `not_before` 带时区起始时刻）及可选 `timeout_seconds`（默认 `21600`）。

观察器对原直播 workflow 保持只读，使用独立状态与回执，不修改原 workflow 状态与通知账本，每次运行至多推进一个活跃的 completed 场次。上一轮子会话树尚未确认停止时不推进新工作；attention 回执需核查，不能对结果不确定的提交盲目重发。外部调度器的周期调用单独启用，适配器代码落地不代表自动调度已在运行。

Cursor 适配器清理失败会记为 `cleanup_failed`，在确认旧写入者退出前仍占用并发名额。适配器已退出而分片回执未收尾时，须核对冻结计划、完整启动身份、Launcher 终态及进程组确实消失，才能对账为失败并按原重试合同恢复；候选文件或日志 success 不等于已验收。运维恢复事务可在观察器 workspace 放置带 `recovery_id` 的 `recovery_hold.json`，让周期检查保持 `recovery_hold`；仅创建该标记的恢复事务可在核验并提交原 active 后撤销，不能手工移除来跳过停止检查。

## 通知适配器

### 单房内容模式与录制策略

`rooms.<id>.content_mode` 支持 `music`（默认）与 `talk`。`music` 维持原唱歌流程；`talk` 不创建或调度内容 AI、不查歌名、不做歌曲 AI 终审，保留实时 ASR 与程序每分钟统计发布。下播后封口已保存录音，执行离线 ASR，再转最终静态页。未分析的 ASR 不强行标成已复核杂谈，页面隐藏点歌跟进和唱歌杂谈分段。

`rooms.<id>.record_mode` 支持 `none`、`audio`、`video`。未指定时继承平台 policy；显式配置只覆盖当前房间。`audio` 将网页播放的16kHz、16bit单声道音频分段保存为 WAV，与实时 ASR 共享采集，不另请求媒体下载地址；关闭 ASR 仍保存音频。`video` 沿用独立 FFmpeg 压缩流录制，`none` 不保存媒体。`talk` 可以选择任一录制模式，欢迎开关保持独立。

所有活动场次固定每300秒运行一次 `session_health` 程序巡检，没有可关闭的房间开关。巡检检查录音/录像增长、已启用的 ASR、页面更新及已启用的内容复核，结果保存在私有 `health.json` 与 `health_history.jsonl`。仅对状态新鲜、同一场、未受平台拒绝的错误或停止采集执行有限恢复，30分钟最多两次；不重启共享服务。调度失败保留本轮结果，runner 后续补链；completed/attention 停止本场巡检。程序巡检不调用内容 AI。

需要完成离线收尾的`talk`房间应至少保存`audio`；`none`只能实时采音，没有素材时离线收尾将保留错误而非伪装完成。

新场次从房间配置读取 `content_mode`。运行中将房间改成 `talk` 并 reload 后，场次管理器同步本场配置，runner 停止旧内容 AI 后继续发布；恢复 `music` 从下一新场生效。已完成场次不回写模式。

### 自动化配置热加载与动态加房

新增房间的欢迎弹幕默认关闭，`rooms.<id>.welcome_enabled` 为严格布尔值，默认 `false`；已有持久化界面开关在重启时保留。

`POST /api/automation/reload` 无请求体，从启动时指定的 `AUTOMATION_CONFIG` 文件读取配置，校验全部成功后执行热加载。支持追加或更新 `rooms`，以及 `session_workflow` 的 `publish`、`model`、`final_model`、`final_subagent`、`final_concurrency`；拒绝删除已有房间，拒绝其他启动参数变化。显式配置 `welcome_enabled` 会在 reload 时更新运行开关，设为关闭会撤销待发送欢迎；未指定时不改变已有运行开关。

热加载保留已有场次目录、URL、通知、已见观众和冷却状态；更新 `publish` 及四个模型路由字段仅用于之后初始化的场次。已有 `config.json` 绑定场次身份后，实时会话、后续终审及冻结分片计划继续使用原路由，不重建或中断已提交任务；回切默认模型也只影响后续场次。空房间启动后，首次热加载可以启动自动化循环。

`model` 与可选 `final_model` 须为非空 `provider/model`，`final_subagent` 须为非空 agent 名，`final_concurrency` 须为1到10的整数（不能用布尔值）；即使工作流关闭也检查已配置的路由。热加载仅做配置校验，不发起模型请求；目标模型的可用性仍由新场预检核实。模型不可用时沿用既有失败处理，不自动切换 provider 或退回旧模型。

动态加房顺序：更新并原子保存配置文件后，调用 `POST /api/automation/reload`；再导入 candidate；最后 `PUT` 完整 fixed policy 加入新房间并提高 `target_rooms`。单独导入 candidate 不加入固定名单。`target_rooms` 不能超过 `MAX_ROOMS`；容量硬上限是启动参数，超过该上限才需要调整并重启。真实容量和房间名单只放本机私有配置。

私有环境文件提供 `RESEND_API_KEY`、`BILI_NOTIFY_FROM`、`BILI_NOTIFY_TO`、`BILI_NOTIFY_CC`。本人通知将 To 设为本人邮箱，CC 设为本人 Pushover 地址；收件人固定从该环境读取，不能由 stdin 或模型添加。

```bash
python -m bilibili_live_monitor.broadcast_email --env-file /PRIVATE/notify.env --dry-run
```

输入为原通知的 JSON；dry-run 验证输入与配置，不发信。实际通知去掉 `--dry-run`。适配器需要返回 `id` 和 RFC `message_id`；邮件服务商的 UUID 不能作为 `In-Reply-To`。旧版只返回 `id` 的适配器须升级，不能冒称已支持同一线程。

先发送原有开播通知。看板双文件首次部署且远端 hash 校验通过后，再以 `Re:` 原主题及 `In-Reply-To` / `References` 回复，附上本场 URL。未知发送回执不自动重发。邮件 accepted 表示适配器确认提交，不代表已经送达或阅读。

## 执行顺序

新开播恢复该房间实时 ASR。本场显式更新 policy 可以降级，跨重启保留该选择，下一场再恢复；不启用自由聊天或点赞。独立 `update_periodic` 会话使用完整模型名，经过 OpenCode 项目校验和 dry-run preflight，不启动或重启 OpenCode 服务。程序每分钟更新看板，每五分钟向同一会话追加复核；busy 时跳过当轮。歌曲查证、灯牌/盲盒和隐私规则沿用实时看板契约。

五分钟复核在核实歌词、歌名或前后文后，可回溯纠正本场旧ASR。校正版写入私有`transcript_corrections.json`，绑定原稿指纹、原因和确切来源引文；不改原始转写。后续AI输入同时提供原文与有效校正版，新校正影响的旧窗口重新复核。原稿被回填替换时，不盲目迁移旧校正，重新查证后再采用；校正与来源均不公开。这里只做文字纠错，不补写缺失歌词或把推断改成原话。

两次新鲜离线确认且录制停止、明确换场或达到时长上限时，冻结本场上界并停止实时派发，确认本场专属 AI 已停止。固定监控主服务继续运行。页面显示本场结束、正在整理最终版，并继续等待最终产物。

本场文件停止变化至少 `seal_seconds` 后，读取本场命名时间范围内的录制源，运行无 VAD 的离线 ASR。源文件只读，转写独立保存在工作区，不覆盖采集数据库。墙钟映射采用文件 UTC 加前序媒体时长的估计，不宣称精确字幕对齐；探测失败项会重新探测，全部选中源文件完成后才能进入终审。不可恢复的媒体进入 `attention`，不把部分稿当作全场完成。

另建 `finalize` 总会话，项目归属使用 `opencode_project`，只向它提交一次完整收尾任务。默认按30分钟分片，前后各60秒上下文，最多4个子任务并行；`final_subagent`须为目标服务实际可用的agent，默认general继承总会话模型。子任务只写独立结果文件，总会话统一合并并处理跨片点歌、未登记歌名。总会话的任务清单和子会话关系用于观察进度。

`session_finalize merge --config ...`校验分片身份、指纹和完整覆盖后统一合并；`session_finalize finish --config ...`复核所有窗口及歌名登记后生成完成标记。会话暂时idle不等于完成，程序不会因此再追加一轮。AI复核完成后，程序在同一URL发布并验证最终页；总会话不能提前宣称页面已发布。`finalize_parallel:false`保留原逐批模式，`final_review_batches`仅用于该兼容模式。

终审也执行ASR回溯纠错：分片提出有来源的局部候选，总会话统一审核并合并私有`transcript_corrections.json`。以当前离线窗口指纹重新定位，不将实时校正按序号套用；原稿与冻结输入不修改。运行`python -m bilibili_live_monitor.session_finalize corrections --config ...`查看有效校正、失效原因与待重审窗口。校正影响的窗口须重新判断歌名、唱聊及声源，并记录当前`correction_id`；未完成时`finish`拒绝收尾。完成标记也绑定校正版本，校正新增、变化或撤销后不可沿用旧完成状态。

终审之外的任何对话、事后汇总或复盘若需复述本场转写内容，落笔前先按窗口 seq 与原稿指纹把有效校正版叠加到对应窗口，引文一律使用校正版；原始`text`只作定位与指纹锚点，未经叠加的原文不直接复述给用户。没有校正记录的窗口按原稿引用，但须知其为未校正稿。原稿与校正双轨并存属设计行为：原稿冻结不变不代表校正未生效，公开快照按白名单不含转写原文同理。

## 恢复与验收

稳定零字节源只在封口和身份核验后从有效媒体清单排除，原件、身份与估计缺口保留在 `offline/manifest.json` 的 `excluded_empty_sources`；有效分片继续ASR，无有效媒体标为 `attention` / `media_status=no_media`。程序Runner与CRM Watch负责idle协调接续（最多3次、间隔300秒，busy跳过），不让Agent自建临时Timer。`supervision.json` 记录发送意图与同会话marker核验；未知发送状态不自动重投。成功后协调清理有120秒宽限，随后执行原stop和再验收。有效终审完成凭证可取得一次600秒publish-only期限，仅用于收尾发布、不允许新派发或无限延期；人工暂停仍须先核现场再显式恢复。CRM发布前须核对接纳版本与current事务一致。

| 操作 | 命令/文件 | 约束 |
|---|---|---|
| 直播中回填预检 | `python -m bilibili_live_monitor.session_backfill --config /PRIVATE/sessions/SESSION/config.json --dry-run` | 只选已封口素材，不推进场次状态 |
| 执行或续跑该回填批次 | 同上去掉 `--dry-run` | `live_backfill/manifest.json`固定批次上界；重复命令续跑同一批，不扩展上界 |
| 直播回填输出 | `live_backfill_segments.json` | 私有；自动优先于完整覆盖的实时窗口，缺口和跨界实时证据保留 |
| 健康巡检预检 | `python -m bilibili_live_monitor.session_health --config /PRIVATE/sessions/SESSION/config.json --dry-run` | 不发起恢复或调度 |
| 检查并建立五分钟巡检链 | 同上改为 `--schedule` | 单场锁、单pending；completed/attention即停；默认由runner自动建立 |
| 健康记录 | `health.json`、`health_history.jsonl` | 与五分钟内容AI复核独立，不创建AI会话；失败录制仅有界resume，不覆盖操作者停用 |

`health_enabled:false`可在本场私有config禁用巡检。调度故障独立记入`health_schedule_error`，publisher继续运行并在后续周期补链。音频采集隔离修改属于常驻采集代码，需采集服务加载新版本；仅重载publisher不能使其生效。

单场文件锁排除重复实例。backend 恢复后按 label 找已有进程，子进程恢复原工作区；离线 ASR 保留已完成文件，终审继续使用该场的会话。超过复核批次预算等普通错误沿用原清理与 `attention` 流程，不报告最终成功。

`finish_timeout` 默认21600秒，从 `live` 进入 `stopping` 时冻结 `finish_deadline`，不因进度或重启续期。预算耗尽后，runner 将 `stage=attention` 并持久保存 `automation_paused`（`reason=finish_timeout`、原 `stage`、`paused_at`、`finish_deadline`），退出自动推进；不 abort 协调会话、不停止已派发 Cursor、不发布异常页。新建会话、协调任务提交、Cursor 启动及重试、自动发布检查同一预算；已派发单片仍保留45分钟上限。manager 与健康巡检不自动恢复此终态。

独立 `audience_watch` 使用自身 `state_file` 中冻结的期限，不借用原 `completed` 场次期限；暂停时保留 `active` 并返回 `paused`，阻止继续推进其他任务。CRM 总协调每十分钟查一次待办，有候选待验收、有空位可补派或只差收尾时才唤醒空闲原会话，最多十次；同一待办可在至少十五分钟后补访一次。无待办不扣额度，未知交接仍须对账。人工恢复须先检查旧写入者和已有成果，再显式清除暂停标记、恢复原阶段并给新的有限期限；独立 watch 还需清除 `active.automation_paused`。这不是自动恢复命令。代码合并或 pull 不等于部署，固定 release 的运行任务只有加载相应新版代码后才采用新行为。

私有 `workflow.json` 记录阶段、URL就绪、错误和收尾进度，`state.json` 记录看板截止点；`/api/automation` 提供逐场工作流状态。验收应覆盖断线重启不重复建场、同线程通知、下播先停止AI、源文件封口、离线转写进入页面、原URL不变和最终停止轮询。合成测试不代替真实部署、邮件送达与模型质量验收。

只上传公开白名单中的两个文件，不上传整个工作区、录制媒体、ASR原文、来源全文或UID。页面随机地址和noindex仅减少发现，不等于身份认证。
