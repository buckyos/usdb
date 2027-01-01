# 日常维护

[返回手册首页](../README.md) · [版本与验证范围](../networks/testnet.md#版本与验证范围)

适用范围：已经配置的节点。始终使用原安装账号和原数据目录。普通重启、补充 Seed 和同契约升级均不需要重新执行 `setup`。

## 查看安装版本

包含版本查询功能的新版工具支持以下命令；旧版若提示不认识 `version`，先使用 `status` 查看发布号。

```bash
usdb-node version
usdb-node --version
usdb-node -V
```

三种写法显示相同内容：当前命令对应的 release、网络及 Chain ID、发布生成时间、USDB 源码版本和安装路径。
查询只读取本地文件，不要求完成 `setup`、启动 Docker 或连接节点 RPC，也不会触发下载或快照校验。
自动采集可使用 `usdb-node version --json`。

`Configured images` 比较节点配置中的服务镜像与当前工具包：

- `UNCONFIGURED`：尚未配置节点，执行 `usdb-node setup`。
- `MATCHES_RELEASE`：配置的镜像与工具包一致；这不能证明正在运行的容器已更新。
- `ACTIVATION_REQUIRED`：配置仍选择其他镜像，按[升级节点](#升级节点)完成停机、激活和启动。
- `UNAVAILABLE`：无法读取配置，仍显示工具版本；使用 `usdb-node doctor` 进一步检查。

安装器会切换 `usdb-node` 入口，所以安装新 release 后，这里立即显示新工具版本。`activate-release` 更新配置，
服务在后续 `up` 时使用该配置。多个 release 可能复用相同镜像，因此工具不根据镜像反推“已激活发布号”；运行状态仍用 `status` 核对。

## 查看已保存的配置

```bash
usdb-node config
usdb-node config --json
```

`config` 按目录、USDB chain、挖矿、铭文与可选 Ord、其他网络端口与防火墙、资源预算、Bitcoin、快照等分组显示配置，
标注每项来自 `node.env` 还是发布包的 `network.env`；另外显示监控策略及其默认值。
容量在文本输出中使用易读单位，JSON 保留配置中的原始字符串。空值明确显示为 `(empty)`。

包含 chain 分组改进的版本，在 **USDB chain** 下集中展示网络与 Chain ID、节点角色、链数据目录、内存预算、
archive/tracing、P2P 地址族与宣告地址、HTTP/WS 监听地址与端口，以及深度重组保护设置。
挖矿地址和线程数位于 **Mining**；铭文来源和 Ord 开关等设置位于 **Inscriptions and optional minting (Ord)**。

Chain 分组还会逐条列出两份 Seed/enode 列表：

| 显示项 | 含义 |
| --- | --- |
| `Configured seeds` | `node.env` 已保存的 `USDB_BOOTNODES`；`0 — no seed saved` 表示已保存空列表 |
| `Release default seeds` | 当前工具包 `bootnodes.json` 提供的设置建议，不代表当前节点已经采用 |
| `matches saved endpoints` / `differs from saved endpoints` | 两份列表的端点是否相同；相同不代表能推断当初的选择方式 |
| `not applied to saved configuration` | 发布包有默认入口，但当前保存的列表为空 |
| `MISSING` / `UNAVAILABLE` | 默认 Seed 文件缺失 / 无法安全读取或格式无效，不能当作已确认的空列表 |

尚未 setup、已配置但缺少 `USDB_BOOTNODES` 字段、空列表和无效列表会分别提示。无效端点的原始值隐藏，避免误填的认证 URL 泄露凭据。
`config --json` 保留按键和来源列出的配置项，并增加 `peer_sources`，包含两份列表、各自状态与数量及是否一致。
查看配置不会将默认 Seed 写入节点配置。Seed 是入网入口，不是当前已连接节点列表；本机对外 enode 和实时连接使用：

```bash
usdb-node peers status
usdb-node peers enode
```

这是**只读的已保存配置**，节点运行或停止时均可查看，不需要 sudo、Docker 或 RPC，也不触发快照下载或校验。
配置文件可能已经修改而容器尚未更新；检查实际运行状态仍使用 `usdb-node status`。
服务内部默认值和调用者 shell 环境覆盖不会展开。通知凭据、钱包和 systemd 单元内容不读取。

密码、凭据、URL 中的认证信息/查询参数、任意附加启动参数及未识别字段的值默认隐藏；JSON 使用同样规则。
所有已保存的键都会列出，未识别不等于无效。输出仍含数据路径和网络地址，分享时按需检查。
未完成配置时会显示 `usdb-node setup` 指引；单纯查看配置不需要重新进入设置向导。

三个命令的用途不同：

| 命令 | 用途 |
| --- | --- |
| `setup` | 面向日常运维的交互式创建/编辑；首次默认安装 controller，编辑前需要 `down` |
| `configure` | 面向脚本的非交互式首次配置入口；与 setup 共用底层配置逻辑，拒绝覆盖已有配置，不安装 controller |
| `config` | 随时查看已保存的配置，不写入文件、不改变服务 |

包含取消提示改进的版本，在 `setup` 中按 `Ctrl+C` 会显示 `Setup cancelled (Ctrl+C)` 并退出，退出码为 130，不显示脚本堆栈。
确认保存前的输入不会写入配置；如果已经进入保存后的防火墙或 controller 操作阶段，取消不代表回滚已完成的操作。
可用 `usdb-node config` 查看已保存结果，需要时执行 `doctor` 检查，再重新运行 `setup`。

`configure --role full` 用于普通同步节点，`bootnode` 用于网络入口节点。`--miner-threads` 仅保存线程数，
不会开启挖矿；`--miner-address` 是保留的兼容参数，首次 full/bootnode 配置应留空，节点就绪后使用 `mining enable --address`。
其他选项说明通过 `usdb-node configure --help`、`usdb-node setup --help` 等查看。

## 日常检查

```bash
usdb-node status
usdb-node peers status
usdb-node resources
```

`status` 检查整体运行，`peers status` 检查实际入网，`resources` 展示配置的内存预算。预算不是实时内存用量；应结合主机监控观察 CPU、内存、磁盘余量和 I/O。

磁盘检查使用实际数据路径，例如：

```bash
df -h /data/usdb
free -h
```

不要只检查系统盘。发现空间持续减少时提前扩容或调整部署；不要删除数据库文件、仍在使用的启动文件或未完成的下载来临时绕过错误。

矿工节点另查 `usdb-node mining status`；执行过网络初始化的节点另查 `usdb-node sourcedao status`。主节点 `READY` 不替代这两类任务的结果。

## 编辑已有配置

新版 `usdb-node setup` 会识别已有 `node.env` 并进入编辑模式，以当前配置为默认值。旧版若仍提示
`node is already configured`，先升级 node kit，或继续使用下表中的独立命令。

```bash
usdb-node down
usdb-node setup
usdb-node doctor
usdb-node up
usdb-node status --watch
```

必须停止整个节点，不能使用 `down --keep-bitcoin` 代替。向导不会自动停止服务；容器仍在运行、
状态无法确认，或存在未完成的 Peer、Mining、SourceDAO 操作时，会拒绝修改并提示处理方法。

向导支持以下配置；原有独立命令继续可用：

| 配置 | 向导行为 | 独立入口 |
| --- | --- | --- |
| 完整 Explorer 支持 | 同时启用 archive 和私有 tracing；已有独立组合默认保留 | `set-query-mode` |
| 本机铸造后端 | 开关 txindex + Ord，直接使用推荐资源值，已有自定义值保留 | `set-minting --enabled on/off`、`minting-status` |
| 整机资源 | 保留当前 auto/manual，按需选择[磁盘档位与比例](resources.md)、调整上限或显式重算 | `set-resource-policy`、`set-bitcoin-profile`、`resources` |
| Bitcoin 入站连接 | 选择本机访问或公开 P2P 监听，保留已有端口 | 原有配置文件中的 Bitcoin P2P 设置 |
| 主机防火墙 | 修改 external/managed 策略和运维 SSH 端口 | `set-firewall-mode`、`firewall apply/check` |

直接回车保留当前值；全程不修改选项时，不改写文件、不重算资源、不重置进度记录。启用/关闭 Ord、
修改资源输入或明确选择重算时，才重新计算预算并清理旧资源切换记录。已有自动模式节点保留当前
`bitcoin / overlap / catchup / steady` 阶段，不会仅因开启 txindex 回退到 Bitcoin 独占阶段；启动时仍检查实际就绪状态，
按原策略推进阶段。新建配置或从 manual 切换至 auto 时从 `bitcoin` 阶段开始。已有链数据和索引保留。
开启 Ord 会在各阶段预留其内存；新资源档位在冷启动阶段只保留 512 MiB 等待进程，catchup 时分配追赶额度，因此 BTC、BH 等服务的预算可能相应调整。这些是自动策略的计算结果，
不是新增的手动配置。修改摘要和容量提示使用 MiB/GiB/TiB（1024 进制），配置文件仍保存精确数值，回车不会按显示精度取整。
开启 archive 不会恢复已裁剪历史；开启 Ord 后仍需等待历史验证、txindex 和 Ord 索引完成，详见[本机铸造后端](../services/control-plane.md#可选的本机铸造后端)。
已有节点首次启用 Ord 时，`setup` 和 `set-minting --enabled on` 都要求目标磁盘至少有 **300 GiB 可用空间**。
容量不足会拒绝保存，保留原配置和索引；复用同一版本的已有索引不重复要求一份新的 300 GiB 预算。
这与运行时默认 **50 GiB 最低剩余空间**是两项独立检查，Bitcoin `txindex` 的新增占用还需另外考虑。

保存前显示修改摘要并校验完整候选配置。取消或校验失败保留原配置；成功保存时，将此前配置备份为同目录的
`node.env.setup-backup`，权限为 `0600`，下一次保存会替换这份备份。数据目录、RPC 凭据、矿工地址、节点身份、
Seed、P2P 地址族、快照选择和 release 镜像保持原值。角色/挖矿变更仍使用 `set-role` 或 `mining enable/disable`，
Seed/P2P 变更使用 `peers` 命令；编辑已有节点时不要给 `setup` 传首次安装的 P2P 参数。

**Node 的修改在下一次 `up` 时使用，不需要 Explorer 的 `prepare --replace`。** 编辑不会重装 controller，也不会直接修改系统防火墙。
若改动影响 managed 防火墙，先按向导提示执行 `usdb-node firewall apply --confirm` 并用 `usdb-node firewall check` 验证，再运行 `doctor/up`。
改成 external 不会移除已经存在的 UFW 规则，需要按实际主机策略维护。原本未安装 controller 的节点继续使用 `up --foreground`，或显式执行 `controller install` 后使用后台启动。

升级 release 与编辑配置是两件事：安装新工具后，先按[升级步骤](#升级节点)激活目标 release，再按需运行 `setup`。
编辑向导不会替你切换镜像；发现仍引用旧 release 时，会提示 `activate-release`。

## 持续观察与告警

包含核心 monitor 的版本默认持续保存本地事件和告警，可通过 [monitor 命令](monitor.md)查询；邮件/webhook 可通过[通知配置](notifications.md)接入。无人值守节点仍可将[状态采集](status.md#自动采集)接入自己的通知系统。至少关注以下变化：

包含观测契约改进的工具提供[结构化证据与持久事故](observations.md)，可作为告警输入。
该功能本身尚不发送邮件或 webhook。

| 观察项 | 需要处理的情况 |
| --- | --- |
| 服务和后台任务 | 新出现 `BLOCKED`、`DEGRADED`、`FAILED`，或进程反复退出 |
| 同步和入网 | 持续没有新进度且日志重复报错；原本有连接的节点持续无 peers；网络在出块而本节点长期不跟随 |
| 主机资源 | 数据盘余量持续下降、内存不足/OOM、磁盘错误 |
| 矿工 | 原本 `ACTIVE` 的节点持续等待或失败；结合资格、上游和日志判断 |
| SourceDAO 初始化 | 任务失败、长时间等待回执，或未完成时逐渐接近初始化期限 |

采集频率和持续时间阈值按主机同步速度及网络实际出块情况设置。保留带时间的连续观察；不要对每次正常等待或单次 RPC 超时自动重启服务。`doctor` 是启动前检查，重复 `sourcedao validate` 是旧检查点复验，都不能代替日常监控。

## SSH 中断后继续观察

以原账号重新登录，确认命令可用后执行：

```bash
usdb-node status --watch
```

默认后台方式下，SSH 中断或 Ctrl+C 不取消启动和同步任务。如果节点已处于 `READY`，继续日常观察即可。若节点尚未就绪且后台任务异常，先查看：

```bash
usdb-node controller status
usdb-node controller logs --follow
```

正常停止后需要继续运行时，先查看可执行的下一步：

```bash
usdb-node up --dry-run
```

确认允许继续启动后执行 `usdb-node up`。`BLOCKED`、`DEGRADED` 或明确导入失败时，先按[故障排查](../troubleshooting/README.md)处理，不能把重复 `up` 当作通用修复。

## 停止与重新启动

需要移除安装或清空数据重新同步时，使用 [卸载节点与清空后重新同步](uninstall.md)中的
`usdb-node uninstall`。默认只预览；普通 `down` 始终保留数据。

**先确认本机没有运行中的 SourceDAO 任务。** 执行过初始化、导出或验证的节点，先运行 `usdb-node sourcedao status`；任务活动时，停机、升级和矿工配置变更会被拒绝。等待任务结束；异常时按[SourceDAO 恢复步骤](../network-admin/sourcedao.md#中断与失败恢复)处理。停止 controller 不会终止独立的 SourceDAO 任务。

| 操作 | 命令 | 实际影响 |
| --- | --- | --- |
| 停止整个节点 | `usdb-node down` | 停止后台编排、本地监控、USDB 服务和 Bitcoin，保留配置、持久数据及开机自启设置 |
| 暂停 USDB、保留 Bitcoin | `usdb-node down --keep-bitcoin` | 停止 USDB 服务，Bitcoin 继续运行 |
| 恢复整个节点 | `usdb-node up` | 使用现有配置和数据继续启动 |
| 只停止后台编排 | `usdb-node controller stop` | 已经启动的容器继续运行；不是停机命令 |
| 关闭编排和监控的开机自动启动 | `usdb-node controller disable` | 停止并禁用编排，关闭监控自启；已运行监控及容器仍需用 `down` 停止 |

计划重启节点时执行：

```bash
usdb-node down
```

等待命令正常完成，再执行：

```bash
usdb-node up
```

Bitcoin 停止时可能需要数分钟完成 UTXO 写盘。终端每 15 秒显示等待时长，并单独列出本次停机的最后阶段日志及其时间；等待时间增长不代表数据库写入进度增长。如果命令报错，先处理错误，不马上关机。

包含停机展示改进的版本会识别 `Flushing UTXO set to disk` 并显示该日志记录的条目数。Core 未报告刷盘完成百分比时，工具不估算百分比或剩余时间；`No newer stage log for ...` 只表示没有新的阶段日志，不能据此判断卡死。
`Mempool saved (27 bytes; completed step)` 表示保存了空交易池文件，是已完成的一步；后续仍可能要写入大量 UTXO。以 `shutdown completed` 的退出结果和命令正常返回确认停机完成，不用强杀代替正常停止。

当前 `down` 按依赖顺序先停止 control-plane、USDB chain、indexer、balance-history，再等待 Ord 完成当前数据库批次，最后停止 Bitcoin（`--keep-bitcoin` 除外）。因此 Ord 落盘期间 Bitcoin RPC 仍可用。

control-plane 收到停止信号后关闭 HTTP 监听，等待已接收的请求完成并刷新日志。终端等待提示中的
`finish active HTTP requests` 表示等待控制台请求结束；服务日志中的 `shutdown started / progress / finished`
记录阶段和耗时。如果一直没有 `shutdown started`，应检查实际运行镜像是否包含退出修复，不能仅凭容器仍为 healthy 判断正在正常退出。

这条 `down` 路径不会因旧的十分钟上限自动强杀 Ord。Ctrl+C 只结束命令等待，不撤销已经提交的 Ord 停止请求；
此前的 USDB 服务可能已停止，Bitcoin 仍保留。重新执行 `usdb-node down` 可继续等待。异常退出会保留容器供检查日志，处理后再执行 `down`。
直接执行 Docker 停止或主机关机仍受各自的超时策略约束。详见 [Ord 停止与排查](../services/ord.md#停止时长时间等待)。
各常驻服务的信号处理及初始化任务的限制见 [Docker 退出检查](../../publish/usdb-docker-shutdown-audit.md)。

`down --keep-bitcoin` 不适合整机断电、完整备份或需要停止全部数据服务的配置变更。启停会中断 RPC/P2P；矿工节点停链期间也无法继续本地挖矿。

`down` 保留矿工角色，后续 `up` 会按原角色恢复。若希望持久停止挖矿而保持节点服务，使用[矿工停用命令](mining.md#停止挖矿)。

## 主机维护和开机恢复

首次交互式 `setup` 默认执行 controller 安装并启用开机自启，不必再单独运行 `controller install`。
`setup --no-controller` 和非交互式 `configure` 会跳过这一步；编辑已有配置也不会重新安装 controller。
`up`、`controller start`、`activate-release` 以及普通 `down` 都保留当前自启设置：手动启动成功不代表已启用自启，停止服务也不会取消自启。
`controller disable` 才会显式关闭自启；执行涉及协议迁移或数据重建的 `upgrade-release --execute` 后，自启也保持关闭，应按升级计划中的步骤恢复。

包含自启检查改进的工具会在 `doctor` 中显示 `Startup after reboot`，并在可执行升级计划的文字输出中显示当前自启状态。
检查同时覆盖 controller 和已启用的 monitor；controller 已 enabled、monitor 仍 disabled 或缺失时会显示非阻断警告。
其他主机、资源或数据检查失败后，只要 release 和配置文件仍可定位，doctor 也会继续独立检查自启，避免遗漏恢复配置。
`USDB_MONITOR_ENABLED=0` 视为用户主动关闭监控；自定义、masked 或带 drop-in 的 unit 先提示人工核对，不直接建议覆盖。
这些查询不会启用服务。需要恢复整套开机启动时再执行建议的 `controller install`，随后用 `up` 启动并验证。

未安装或未启用时提示 `WARN` 和安装命令，不会导致预检失败或自动启用服务；有意使用前台模式、或希望停机后不自动恢复时，可以保留该设置。
提示会保留已识别的 `--sync-timeout-secs`、`--skip-pull`；自定义或被屏蔽的 unit 则要求先检查 `controller status`。

### 已有数据的跨重启恢复

以下行为适用于已完成前台初始化、使用原生 AssumeUTXO 和自动资源策略 v2 的节点。首次升级按正常流程完整 `down`、升级、`up`。用 `doctor` 分别核对 controller 和 monitor 的开机设置。已有 controller 的常驻容器由工具包设置为 `restart=no`，包括已启用的 Ord。controller 随系统启动后按依赖顺序恢复。禁用 controller 后手动 `up` 仍能运行，不会重新启用开机启动。独立 Explorer、外部管理页和单独调用的 Docker 脚本有自己的启动设置。

受管常驻服务在同一次开机中单独退出时，Docker 不会自动反复拉起。请检查服务日志和监控。仅重启 Docker 也可能需要人工检查。旧版安装中尚未更新策略的容器可能仍保留 Docker 自启。升级时不要混用旧版脚本。专用账号的标准 unit 如果需要更新，请由管理员按原安装方式执行发行版安装器。

```bash
usdb-node status --details
usdb-node up --dry-run
usdb-node controller status
```

| 上次退出情况 | 工具包处理 |
| --- | --- |
| 正常执行过完整 `down`，旧容器已移除 | 沿用原有启动流程 |
| 所有常驻服务在本次开机前正常退出，退出码都是 0 | 复核身份、挂载和授权后显示 `READY_TO_START`。支持尚无上次运行记录的旧节点 |
| 所有常驻服务都是 255，进程开始于上次开机，本次开机后 10 分钟内登记退出且时间跨度不超过 60 秒 | 必须匹配上次健康运行的启动 ID、发行版、容器、进程启动时间和数据目录身份，才允许恢复一次 |
| 混合退出、OOM、单项失败、身份或授权变化、数据只读、未决操作、其他容器占用可写目录或事故记录不可验证 | 禁止按整组重启放行。查看状态说明和日志，先处理具体原因 |

`status --json` 的 `checks.runtime.restart.kind` 区分 `clean_shutdown` 和 `interrupted_host`。状态检查与预演不会消费恢复机会。手动 `up` 与启用的 controller 共用检查。恢复前在配置目录的私有 `node.restart.json` 记录退出证据和本次尝试。运行恢复后再记录新的容器身份。失败后先保留该文件、Docker 退出详情和日志，核对磁盘及上游状态，避免用反复 `down/up` 或删除记录掩盖问题。矿工仍需通过原授权和在线上游版本检查。主机本地检查无法排除另一台主机正在运行克隆矿工。

VM 重启时，有效内存可能相差少量页面。仅在漂移不超过原容量 0.1% 和 16 MiB 两者中的较小值时，v2 自动预算可按现值复算系统预留。服务限额、缓存和外部预留都必须不变，所有可达阶段继续满足实际容量及最低门槛。只读检查不修改原资源计划。超出容差时按 `usdb-node resources` 的实际提示处理。

Docker 异常关机后可能留下已退出、无名称、无 Compose 项目和服务标签的临时容器记录。仅重启时的写入者检查会跳过这样的记录。若预期服务缺失、仍有运行中的容器无法检查，或可写目录有冲突，仍需人工处理。请勿用清理全部 Docker 容器来绕过检查。

### 归档首节点的本地出块

配套升级工具包和链镜像后，受管节点在启动或重建链容器时检查矿工授权。记录为 `first-node` 且使用 `archive` 的矿工会自动启用 `--miner.usdb-durable-head`，无需再次声明首节点或改动收益地址。普通 full 节点仍可能从最近可用的状态恢复并向对等节点补块。单独升级工具包、安装后未重建容器或仅看到 `eth_mining=true` 都不足以证明保护已经生效。

1. 用 `usdb-node status` 和 `usdb-node mining status` 检查实际角色、参数和挖矿进度。切换资源阶段时，链容器可能重启并重新生成 DAG。请继续确认新区块高度和哈希。
2. 新版归档首节点首次本地主链封块后，链日志应出现 `Persisted USDB local canonical head`。停机备份、迁盘和恢复时，保持数据目录内 `geth/usdb-local-head.json` 与 `geth/chaindata`、节点身份及原有授权一致。检查点不包含密钥，无法独立恢复区块。
3. 如果出现 `USDB durable head unavailable` 或 `USDB mining halted pending storage review`，先保留原始日志、检查点和数据库。检查磁盘可写性、剩余空间、I/O 错误和上次运行记录，与可信节点比对相同高度的块哈希和父链。不要删除检查点、重写链头或强制重新授权。排除存储故障并确认数据一致后再重启。

参见[首节点持久性实验与限制](../../publish/usdb-first-node-head-durability.md)。虚拟机强停验收不覆盖物理盘断电。

### 计划维护与保持停机

正常主机维护前先执行 `usdb-node down` 并等待成功，再通过主机管理流程重启。默认配置的后台编排已启用开机启动，开机后会继续检查和启动节点；重新登录后确认 `status` 和 `peers status`。

如果希望主机重启后**仍保持节点停止**，先按顺序执行：

```bash
usdb-node down
usdb-node controller disable
```

从旧版本升级后，这两个命令也需要覆盖遗留的 `usdb-console-monitor`。
r38 遗留服务未停用时，按[卸载前的兼容处理](uninstall.md#先预览再停机执行)补充停用旧监控。

之后需要恢复默认行为时执行：

```bash
usdb-node controller install
usdb-node doctor
usdb-node up
```

节点已经就绪时，controller 显示 `inactive (dead)` 不需要重新安装或反复重启；以节点状态为准。

## 升级节点

先从网络运维方取得目标版本及其升级说明。确认它允许保留现有数据，并检查[版本页](../networks/testnet.md)中的已知问题。

| 变更 | 处理方式 |
| --- | --- |
| 同一网络，目标版本明确支持现有数据，工具兼容检查通过 | 可以按下面的原地升级顺序执行 |
| 旧 BH 快照/全量同步切到 AssumeUTXO | 单独安排数据保留和重建，不套用原地升级 |
| 网络重置、更换网络标识或创世块 | 按新网络部署通知执行，保留旧配置和数据供核查 |
| 版本或数据兼容检查失败 | 运行只读 `upgrade-plan`；按[升级预检与保留数据重建](upgrade.md)处理，不能手改 ID |

**`rN` 数字增加不保证数据兼容。** 同样的网络名也不保证新旧数据库可以直接复用。

原地升级顺序如下，每一步成功后再继续：

以下步骤适用于同一网络。切换 `v0` → `v1` 等不同网络时，使用[跨网络设置与旧自启处理](upgrade.md#安装工具激活版本与切换网络)；
安装器切换的是工具入口，目标网络尚未配置时需要独立 `setup`，不能直接 `activate-release`。

1. 记录当前版本、节点状态和目标版本，确认 SourceDAO 任务已结束，安排停机窗口及所需备份。
2. 使用当前工具执行 `usdb-node down`，等待整个节点停止。
3. 按[安装页第 2 步](install.md#2-下载并安装节点工具)安装目标版本工具。只执行工具安装，不继续首次 `setup`。
   已打开的 `status --watch` / `top --watch` 仍使用启动时加载的旧代码；用 `Ctrl+C` 退出后重新运行，
   使观察端读取新版策略和状态格式。退出观察命令不会停止节点服务。
4. 新工具支持 `upgrade-plan` 时，先运行它核对准确的旧包与目标包；只有 `compatible` 且 `executable=true` 才继续下面的原地激活。协议接管或需要重建时改走[受控升级流程](upgrade.md)，保留旧包和数据。
   再完成配置中的版本切换，并查看 controller 是否需要额外操作：

```bash
usdb-node upgrade-plan
usdb-node activate-release
usdb-node status
```

正常 `setup` 已安装并启用 controller，普通换版不必重复安装。包含后台服务自动检查改进的工具会在下一步 `up` 中补齐缺失的核心 monitor（显式关闭时保持关闭），安全停用已识别的旧 console observer，并刷新可识别的旧版标准 unit。超时、镜像拉取选项及已有的开机启动开关会保留；从旧 observer 迁移时保留它的开机启动设置；首次补装的 monitor 沿用 controller 的设置。

部分旧版安装器末尾仍将 `usdb-node controller install` 列为升级步骤。目标工具已支持上述自动检查时，不必因这条旧提示重复安装；新版安装器已将它改为条件说明。

如果 controller 本身从未安装，先执行 `usdb-node controller install`，或继续有意选择的 `up --foreground`。自定义 unit、systemd 覆盖配置、mask 或无法可靠观察的状态会给出明确错误，不会被自动覆盖。旧工具仍按 [controller 诊断](status.md#后台任务状态)或该版本升级说明处理。

```bash
usdb-node doctor
```

安装工具和 `activate-release` 不会拉取服务镜像，镜像由 `up` 准备。升级后若旧版创建的 `geth/nodekey`
不能由当前账号直接读取，且新版 chain 镜像尚未缓存，`doctor` 会显示 `PENDING P2P identity`；这是待完成检查，
可以继续 `up`。工具会先下载镜像，再验证原身份，通过后才启动服务。实际身份缺失、损坏或读取失败仍会阻断。
只检查而不启动的方式见[管理 P2P 节点身份](identity.md)。

5. 检查通过后恢复运行：

```bash
usdb-node up
```

即使核心节点已经 `READY`，后台 `up` 仍会检查 monitor 并启动私有控制台。升级后长期运行的旧 monitor 会单独重启以加载新版工具，Bitcoin、BH、Indexer 和 Chain 不会因这项监控修复被重启。
修复需要权限时会请求 sudo；安装或启动失败会使本次 `up` 返回非零，并提示处理方法。核心服务原有的 `READY` 状态不等于本次后台服务检查成功。
`up --no-watch` 完成检查后直接返回；`--dry-run` 和 `--foreground` 不执行这项 systemd 修复。

6. 用 `status` 和 `peers status` 确认恢复到 `READY`，实际连接和同步正常。

安装新工具不等于运行中的服务已经升级。`ACTIVATION_REQUIRED` 应在完成切换后消失；兼容检查失败时，不手改配置中的镜像、数据身份或网络参数。

升级失败时保留原工具包、配置备份及日志。**重新指向旧工具不等于完成回滚**，运行镜像和数据也必须匹配；具体回退按目标版本的说明执行。

## 备份与恢复边界

备份应覆盖以下内容，并保存到节点数据盘之外的受控位置：

| 内容 | 需要保留的原因 |
| --- | --- |
| 原运行账号下 `~/.config/usdb/<网络标识>/` | 私有配置、凭据引用、节点任务和本地运维状态 |
| 实际数据根下的持久数据、节点身份和启动状态 | 恢复同步进度、链数据及节点身份；路径以配置为准 |
| 当前版本号、对应工具包与校验材料 | 恢复匹配的运行环境 |
| 故障或升级前后的相关日志 | 解释恢复时的数据和任务状态 |

配置目录和数据根需要作为同一次停机的一致备份保存。先执行 `usdb-node down`，等所有服务正常停止后，再用现有备份系统复制或快照这些目录。包含 Bitcoin 的完整备份不能使用 `--keep-bitcoin`。

私钥、钱包、管理员签名材料按独立的密钥保管方案备份，不上传公开工单。只复制 `node.env` 不能恢复整套节点；启动快照文件也不能代替运行中所有服务的完整备份。

执行过 SourceDAO 初始化的节点还需配套保留私有 `state.json`、`state.json.transactions.json`、任务记录和日志，公开导出不能替代这些恢复材料。任务结束后再做一致备份，具体见[SourceDAO 备份说明](../network-admin/sourcedao.md#维护期间的互斥与备份)。

恢复前核对原版本、网络、运行账号、挂载点、路径和文件权限。在独立恢复位置保留原备份，按备份方案完成恢复和验证后再投入使用，不直接覆盖仍在运行的节点。当前手册不提供跨版本数据库迁移或任意备份的一键恢复命令。

## 调整资源预算

默认使用自动内存策略。主机扩容或增加同机服务后，先查看 `usdb-node resources`。确需重新计算时，在停机窗口执行：

```bash
usdb-node down
usdb-node set-resource-policy --mode auto
usdb-node resources
usdb-node doctor
```

核对新的预算后执行 `usdb-node up`。新版把旧自动 `steady` 重新归为 `catchup`，按实时观测确认全部完成。
只安装工具包保留运行中节点的预算；停机后的运行阶段 `up` 可以重算并采用新版策略。
同机还有其他服务时，需要为它们预留实际额度，不能将节点预算之外的内存视作无限可用。

原生 AssumeUTXO 节点在 `overlap` 阶段同时运行 Bitcoin 历史验证和 BH 基线启动。新版策略给
Bitcoin 增加内存余量，并为 BH 保留至少 8 GiB（用户原有显式上限不足时保持原上限）。例如有效内存
32 GiB 的主机，该阶段分配 Bitcoin 12 GiB、BH 8 GiB；Bitcoin dbcache 不随容器额度一起增大。
前台就绪后进入 `catchup`，不要求 Bitcoin 历史验证先完成；全部同步任务持续完成后才进入
`steady` 并降低预算。已有节点缩容至 16/20 GB 的流程与边界见[运行预算与 VM 缩容](resources.md#同步完成后的运行预算与-vm-缩容)。

若升级时节点仍处于旧 `overlap` 配额，先用原版本 `down`，安装新版工具后执行
`usdb-node set-resource-policy --mode auto` 重算，再执行 `activate-release`、`doctor`、`up`。
数据无需清除；已在 `steady` 的节点不会因此重做基线同步。
通过 [资源历史](resource-history.md) 核对实际容器上限、swap 和内存压力，不能只看主机剩余内存。

更多故障处理见[故障排查](../troubleshooting/README.md)。
