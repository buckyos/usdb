# 单节点核心监控

[节点状态](status.md) · [观测契约](observations.md) · [维护](maintenance.md)

## 已确认的方案与实施顺序

监控是默认启用的单节点核心运维服务，首先用于自有测试网，同时支持外部节点。
每个节点独立保存配置和记录。集群集中管理、外部心跳、主机断电/断网检测不在首期范围。
monitor 不参与共识，不自动修复服务或解除深重组保护。

第一批提供常驻服务、setup/controller/up/down 接入、本地事件库、规则状态、查询命令和控制台展示。
第二批增加 [Webhook/SMTP 通知](notifications.md)、独立持久队列、文件与网页配置；故障持续时按
级别控制通知频率，获得有效恢复证据后自动结束。没有配置通知时，本地事件记录仍独立工作。

以下命令随包含本功能的新 node-kit 提供；现网旧版本不会因文档更新自动获得这些能力。
控制台展示新增事件还需要配套的 `usdb-services` 镜像。

## 职责和生命周期

controller 编排启动和同步阶段；monitor 持续观察服务并记录事件；control-plane 展示
状态与历史。monitor 由宿主机 systemd 管理，独立于控制台和 controller 的进程生命周期。
原 console observer 的采集和安全投影继续复用，由核心 monitor 统一调度，避免双重采集。

首次 setup 默认启用 monitor，允许关闭；重复 setup 和升级保留用户选择。
controller install 安装服务定义和开机策略，up 实际启动。前台部署可显式运行 monitor。
显式 down 记录计划停机并停止 monitor，再停止业务服务；意外 Docker 故障不级联停止
monitor。升级沿用 down → 安装/激活版本 → 更新服务定义 → up 的流程。
配置、节点身份和事件库位于稳定的私有节点目录，不随 release 目录替换。

up 恢复已有告警并开始新的观测会话。停机、采集缺口及重启空档不算连续故障或恢复时间。
普通规则有启动宽限期，持久严重事故立即呈现。禁用监控时控制台明确显示监控关闭。
监控关闭或停止不删除事件、历史记录或事故，不清除节点的保护状态。

## 持久事件与告警

控制器因缩容拒绝在线重算时，`CONTROLLER_FAILED` 的证据包含 `exit_code`、`exit_status`、
原因、原容量和当前有效内存、可确认的活动服务以及恢复建议。`exit_status=2` 表示控制器请求人工处理。
当前资源冲突不会被历史退出过滤隐藏。服务可能仍在同步，先核对[资源检查结果](resources.md)
和区块高度，再决定是否安排维护。

SQLite 保存稳定节点 ID、版本化元数据、事件历史、当前告警及规则计算状态。
事件与告警变化事务提交，进程重启后可继续查询；通知使用独立持久游标消费这些事件。
通知未配置、投递失败或外部网络异常均不影响本地事件落盘。

事件记录发生/发现时间、服务、稳定代码、严重程度、结构化证据和日志排查线索；未知
源时间不伪造。只保存白名单证据，不复制凭据、原始 RPC 错误、完整环境或完整服务日志。
同一故障重复采样更新最近观察时间/次数，只在首次、升级、关键状态变化和恢复时追加事件。
历史按时间与数量清理，活动事故和告警保留；数据库写入失败必须在 journal 和状态中可见。
数据库版本不兼容时拒绝写入，不能偷偷重建或清空历史；升级前应备份，回退需使用兼容版本。

告警经过 pending → firing → resolved，unknown 不代表恢复。持续故障按严重级别定期通知，
无须 ack 或人工消警。严重事故源仍然 latched；monitor 在保护标记已解除、事故源可读且为空、
并连续获得新鲜 READY 观测后自动登记恢复，不修改 halted.json 或链数据。历史记录保留。
每次重复发生的普通告警有独立生命周期。

## 操作入口

```bash
usdb-node monitor status
usdb-node monitor status --json
usdb-node monitor alerts --json
usdb-node monitor events --limit 100
usdb-node monitor events --service usdb_chain --severity critical --json
usdb-node monitor events --since 2026-09-24T00:00:00Z --json
usdb-node monitor events --id EVENT_ID --json
```

查询直接读取本地记录，不依赖业务 RPC。事件详情包含稳定 ID 和结构化证据，`--json`
可用于导出；默认最近 100 条，单次上限 1000 条。`alerts` 包含 pending 和 firing。
事件使用 `usdb-node-event:v1`，包含节点 ID 和稳定网络身份，便于后续统一接收与去重。
控制台按严重程度优先展示最多 32 个活动告警和最近 20 个事件，完整记录通过 CLI 查询。

旧版的 `monitor ack` 和 `monitor resolve` 入口已移除；已有审计历史保留，不影响自动恢复。

采集规则配置修改要求节点和监控已停止；通知配置支持在线修改：

```bash
usdb-node down
usdb-node monitor configure --enabled on --interval-secs 30
usdb-node monitor configure --warning-after-secs 120 --critical-after-secs 600
usdb-node up
```

`--enabled off` 关闭监控并保留记录；首次 `configure --monitor off` 也可关闭。
setup 中的对应问题默认开启，重复 setup 按回车保持现值。通知配置使用独立文件或控制台表单，
参见 [通知配置与投递](notifications.md)。

标准 systemd unit 为 `usdb-node-monitor-<bundle-id>.service`。`up` 迁移可识别的旧
`usdb-console-monitor-<bundle-id>.service`：先停止并禁用旧进程，保留其 unit 文件供核查，
再启动核心 monitor。旧 unit 或覆盖配置被用户修改时，不自动覆盖。`controller disable`
同时关闭配套 monitor 的开机启动策略，不改写 `USDB_MONITOR_ENABLED`；手动 up 不重新启用
开机启动，显式 controller install 才恢复默认策略。

前台部署另开终端执行 `usdb-node monitor run`。旧 `usdb-node console monitor` 是同一入口的
兼容别名；单实例锁阻止重复运行。前台进程先用 Ctrl-C 正常退出，再执行 down；如果 down
发现前台 monitor 仍在退出，会提示重试，不在观察仍进行时继续停止业务服务。
`console export` 仍可生成一次性观测，核心 monitor 运行时不会覆盖其控制台快照。

## 事件存储与备份

资源诊断另有独立的周期采样、历史库和查询入口，详见 [资源历史与内存压力排查](resource-history.md)。
它可关联冷启动阶段、容器内存压力、服务进度和探针耗时；服务 RPC 超时不阻断资源历史采样。

当前数据库版本为 `1`，保存在 `node.env` 所在目录的 `monitor/events.sqlite3`，规则配置为
同目录的 `monitor/config.json`；目录权限 0700，文件 0600。数据库绑定稳定网络身份，
同一网络的 release 升级保留节点 ID。不要把整个私有 monitor 目录挂载给网页容器；
控制台只读取既有 `console/node-progress.json` 中受限的告警和最近事件投影。
快照导出失败会记录 `CONSOLE_EXPORT_FAILED` 并继续本地采集；控制台恢复后记录恢复事件。

完整备份先执行 down 并确认 monitor 已停止，再备份整个 monitor 目录（包括存在的
SQLite WAL/SHM 文件）。数据库损坏、权限不符或版本不兼容时会明确失败，不自动重建。
磁盘故障时无法保证继续落盘；应保留数据库并检查 monitor 的 systemd journal。

## 首期规则原则

默认每 30 秒采集，普通服务探测整轮上限 25 秒，独立事故检查另有最多 5 秒预算。
原生模式下整轮超时仍可保留[本轮已完成的服务检查](resource-history.md)，这类结果不能证明告警已恢复。
普通服务启动宽限 120 秒，异常连续 120 秒 warning、600 秒 critical，恢复需连续 60 秒
有效证据。同步停滞在确认上游推进后连续 900 秒 warning、1800 秒 critical。
历史默认保留 90 天、最近 20000 个普通事件，活动告警/事故关联事件不受此清理上限影响。
规则参数可通过 `monitor configure --help` 查看。规则策略在每次启动时记录到本地事件中。
critical 表示影响严重；latched/manual_intervention 描述事故源的保护状态，修复后监控自动确认恢复。

- `DEEP_REORG_HALTED`：首次有效观测立即 critical，证据损坏但已知标记存在仍保留事故。
- 采集失败、证据无法读取：监控能力异常，与服务故障分别记录。
- 服务异常退出、容器不健康、RPC 持续不可用：按启动阶段及连续时间判定。
- 共识就绪退化：已观察到就绪后持续未就绪；正常首次同步不按未就绪直接告警。
- 同步停滞：仅在上游实际推进而本地提交不推进时成立，重组、进度变化及采集缺口重置窗口。
- 容器 OOM 和重启：保存实际观察到的证据；容器 ID 改变后重新建立计数基线。

Core 初始化时，明确的 RPC `-28` 预热响应可结合本次容器运行的日志阶段单独观察。
仅当容器仍在运行、没有 OOM/异常退出证据，且 monitor 尚未观察到本次运行 RPC 成功响应时，
不会仅因预热期间的 Docker `unhealthy` 报 `SERVICE_UNAVAILABLE`。这也不会清除已有的服务故障告警。
已开放 RPC 后再次失联、认证/连接失败、进程退出等仍按原有故障规则处理。

阶段或计数持续没有推进达到 `--stall-after-secs`（默认 900 秒），产生 `STARTUP_STALLED` warning；
持续超过后续升级窗口（默认再 900 秒）升为 critical。告警表示“没有观察到启动进展”，
应结合 Core 日志及资源情况排查，不等于已证明数据损坏，也不会自动重启服务。
重复的 `-28`、相同日志行和相同百分比不会刷新进度时间；日志缺失时从本次进程启动计算等待时间。
日志轮转或 monitor 重启不能把等待时间重新算起。新的阶段/计数推进或 RPC 恢复后，
仍需满足连续恢复窗口才清除已经触发的启动停滞告警；预热响应本身不能证明恢复。

AssumeUTXO 冷启动时，BH 先导入 UTXO、回放并核验 genesis 基线，之后才开放 RPC。
因此这段时间 Docker 的端口健康检查可能显示 `unhealthy`，但不等于同步失败。
monitor 会结合本次容器启动后的原生进度记录判断：容器仍在运行、没有 OOM/异常退出证据，
且进度记录未过期时，不会仅因 RPC 尚未开放而触发 `SERVICE_UNAVAILABLE`。
RPC 仍显示不可用，BH 仍显示导入/同步/核验，不能据此认为已经就绪或跳过下游启动检查。

进度新鲜度使用同步停滞窗口（`--stall-after-secs`，默认 900 秒）；等待 Bitcoin 区块时使用
服务写入的等待进度。反复读取同一份文件不会刷新这个时间，旧容器遗留记录也不能证明新进程正常。
记录过期、丢失或无效时恢复通常的故障判定；应结合 BH 日志检查进度是否停滞，核验阶段也适用此边界。
基线封存后，或已观察到本次容器运行开放 RPC 后，再次失联也不会使用这个启动例外。
OOM、重启循环及持久严重事故仍独立记录和告警。

包含核验进度改进的 BH 镜像会在实际扫描批次推进时更新进度文件，约每 10 秒记录一次，
切换子阶段时立即记录。进度计数不再变化时不会只靠定时器刷新文件，因此核验持续很久但仍在推进
不会单纯因阶段开始时间过早而误报；扫描真正停滞仍受上面的新鲜度窗口约束。
该功能需要配套升级 `usdb-services` 镜像和 node-kit，旧镜像不会因宿主机工具升级自动增加核验进度。

`status --watch` 中 BH 的 `VERIFYING` 说明会显示当前子阶段及已处理记录数：

| 子阶段 | 含义 |
| --- | --- |
| `scanning UTXOs and rebuilding balances` | 一次扫描本地 BH 数据库的 UTXO，同时计算状态摘要、独立按脚本汇总余额。 |
| `scanning stored balances` | 扫描本地余额表，提取基线高度的有效余额并计算摘要。 |
| `checking rebuilt balances` | 扫描临时聚合结果，核对记录数、总金额和余额摘要。 |

记录数在切换子阶段后从零开始，只代表该子阶段的扫描量。前两步的准确总量尚未知，
只显示已扫描数；最后一步可显示已扫描数/总数。单个子阶段扫完仍是 `VERIFYING`，
必须完成内容比较、封存和 RPC 启动才可能就绪。

合并扫描需要新版 BH 镜像。旧版仍可能分别显示 `scanning stored UTXOs` 和
`rebuilding balances from UTXOs`，工具兼容这些进度记录。合并减少一次完整的 UTXO 读取，
但余额表扫描、临时聚合读写和比较仍然保留，不代表核验耗时减半。

包含核验日志持久化改进的 BH 镜像，会把核验开始、各扫描阶段开始/完成、余额比较结果、
封存发布及已封存基线复用写入 BH 的文件日志。记录包含高度、扫描条数、有效结果条数、
汇总金额和摘要、耗时及平均处理速度；失败或取消时记录最后观测到的阶段、扫描进度和原因。
`scanned` 是实际扫描条数，`rows` 是有效结果条数，余额表中的多条历史记录可能归并为一个有效余额。
`scanned_per_second` 是该阶段的平均扫描速度；比较阶段的耗时与整轮核验耗时分别记录。
扫描完成和 `matched=true` 不等于已经发布，最终以 `Native bootstrap published` 为准；
正常重启复用基线会记录 `Native bootstrap reused`。

关键起止/结果立即记录；扫描继续推进时，文件日志每 60 秒最多追加一次进度。
现有约 10 秒的状态进度文件更新、资源采样和容器进度输出保留原有频率，不靠空转定时器伪造进度。
以约 113 分钟的核验估算，新增文件日志约几十 KB，实际大小随运行时长和失败次数变化。

持久化日志在 **BH 数据目录的 `logs/`** 下，当前文件为 `balance-history_rCURRENT.log`，
历史轮转文件为 `balance-history_r*.log`。可检索 `Native balance verification`、
`Bootstrap origin scan`、`Native balance comparison` 和 `Native bootstrap`。
`usdb-node logs balance-history` 查看的是容器输出；容器重建后追查上次核验应读取上述文件。
文件日志沿用服务现有日志级别和轮转策略，默认 INFO、单文件约 100 MB、保留 20 个轮转文件；
达到保留上限后旧记录仍会被清理。改进需要升级 `usdb-services` 镜像，升级前遗漏的日志不能补回，
也无需为了产生日志清除数据或重新核验。

包含原生启动 RPC 重试改进的 BH 镜像，在基线检查、回放、核验后的封存检查中，
遇到 Bitcoin RPC 暂时超时、连接中断、Core 正在加载（`-28`），以及暂时限流或网关不可用时，
会重试当前的只读请求。每个请求最多尝试 6 次，等待间隔依次为 2、4、8、16、20 秒，
实际耗时还包括请求本身的耗时。等待期间可响应停止信号；已发出的请求仍需等待返回或传输超时。

BH 日志中的 `Native bootstrap RPC retry` 会列出请求、尝试次数、已耗时及下次等待时间；
恢复后记录 `Native bootstrap RPC recovered`。核验扫描已经完成时，重试成功会继续封存前检查，
不会仅因为这一次暂时 RPC 故障重新扫描。重试不会刷新扫描计数或伪造进度，也不代表节点已经就绪。

如果出现 `retries exhausted`，说明本次请求持续失败，启动仍会退出并保留可恢复的 staging 数据；
此时应结合 Bitcoin 日志和资源历史排查持续的 RPC、内存或磁盘问题。
进程退出后再启动仍可能重新执行未封存的核验，本改进不保存可跨进程复用的核验结果。
认证失败、无效响应、参数错误和网络/基线哈希不一致仍立即失败，不能通过重试绕过。
该功能需要升级对应的 `usdb-services` 镜像；无需清除现有数据或修改配置。

可选组件关闭属于预期状态；controller 正常完成不算退出故障。单节点链头不推进不能证明
整个网络停摆。首期只使用已存在的观测证据，不伪造内部重试次数或短暂 Docker 事件历史。

## 验收要求

使用临时节点目录、假 systemd/RPC 和可控时间验证：重启后事件和事故保留；重复采样
不刷屏；未知/过期证据不解除告警；计划停机无误报；禁用选择升级后保留；旧 observer
安全迁移且不会双运行；采集超时不阻塞事件查询和退出；数据库错误不报告记录正常；
CLI/控制台快照不泄露敏感信息；node-kit 打包和完整升级入口可用。

## 磁盘内核错误告警

monitor 每分钟最多读取一次当前启动、最近 24 小时内的磁盘相关 kernel journal，单次最多保留 128 条匹配记录，
3 秒超时。只保存错误分类、计数和时间，不导出原始内核日志或其中的文件路径。
发现块设备 I/O 错误、ATA 链路复位/CRC 错误、已识别的文件系统错误或只读切换时，立即产生
`DISK_KERNEL_ERRORS` critical 告警。该证据属于整个宿主机，不能据此断言一定是 Ord 所在盘或 SSD 本体损坏。

```bash
usdb-node monitor status
usdb-node monitor alerts --json
usdb-node monitor events --service host --json
# 由具备日志读取权限的运维账号核对完整证据：
sudo journalctl -k -b --since '24 hours ago'
```

采样不自动提权。监控使用 `journalctl --system -k --boot`。筛选结果为空时，再读取本次启动内一条内核记录的来源字段，确认日志对该进程可见。两次查询共用 3 秒时限。退出码 1 且无输出需要通过可见性检查，任何 stderr、部分输出或证据不足均不能作为无错误的依据。

`usdb-node monitor status --json` 中的 `disk_health` 与节点就绪状态独立。采集不可用时报告 `unavailable`，达到告警阈值后触发 `DISK_HEALTH_UNAVAILABLE`。采样超过 180 秒显示 `stale`。缺失或过期的证据不会解除已触发的 `DISK_KERNEL_ERRORS`。

| `reason_code` | 建议检查 |
| --- | --- |
| `JOURNAL_UNSUPPORTED` | 核对已安装工具包和 journalctl 版本，重启仍在运行旧代码的监控服务 |
| `JOURNAL_PERMISSION` | 核对监控进程的实际组和系统日志读取权限 |
| `JOURNAL_TIMEOUT` | 检查主机负载、日志量和查询耗时 |
| `JOURNAL_MISSING` | 检查 journalctl 是否安装及服务 PATH |
| `JOURNAL_INCOMPLETE` | 核对当前启动的日志留存、可见性和记录格式 |
| `JOURNAL_OUTPUT_LIMIT` | 查询结果超过 512 KiB，尽快在主机上检查错误频率和记录大小 |
| `JOURNAL_UNAVAILABLE` | 检查日志服务和监控进程 |

### 监控服务的日志权限

已有读权限的节点只需在升级后重启监控服务。遇到权限不足时，管理员可以在支持该选项的标准发布安装命令末尾追加 `--monitor-journal enable`。**这会让该网络的监控进程及其子进程读取整个系统日志，范围包括其他服务的日志**。请先确认符合主机访问策略。安装器仅设置监控单元的 `SupplementaryGroups=systemd-journal`，不修改登录账号组、bootstrap 或业务容器。新装默认不授予，覆盖安装不传参数会保留已有选择。`--monitor-journal disable` 移除该单元附加组，账号已有的权限不受影响。手动部署和自定义单元需自行管理权限。

安装器不会自动启停服务。以下以 v1 测试网为例，已运行的监控由管理员重启后，使用节点账号核对状态。停用中的监控无需启动。

```bash
sudo systemctl try-restart usdb-node-monitor-usdb-testnet-v1.service
sudo -iu usdb /home/usdb/.local/bin/usdb-node monitor status
```

以实际服务的采样结果为准。登录 shell 的组列表不会体现服务附加组。默认每分钟刷新一次，连续有效样本达到恢复窗口（默认 60 秒）后告警自动解除。

告警恢复只表示连续成功采样中，当前启动的最近 24 小时窗口已无匹配错误，**不代表硬件已修复**。
日志轮转、主机重启或日志未持久化会限制可见历史，已有事件记录继续保留；计数达上限时标记 `truncated`。
监控关闭或未运行时不采样。它不运行 SMART 自检或磁盘压测，也不因错误告警自动停机、重启或修改节点就绪状态。
吞吐慢、Ord 长时间提交和高 I/O 等待本身不会触发硬件错误告警。
