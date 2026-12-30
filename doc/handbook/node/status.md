# 状态与同步进度

[返回手册首页](../README.md) · [版本与验证范围](../networks/testnet.md#版本与验证范围)

本页的基础命令适用于 r25；新增的 controller 诊断见[后台任务状态](#后台任务状态)，需使用包含该功能的工具版本。屏幕布局、详细进度和错误提示可能随版本变化；判定运行是否正常时，同时看总体状态、具体阶段、最近进度和日志。

## 先看总体状态

```bash
usdb-node status
```

先读 `Overall`，再读失败检查项及 `Next actions`。命令只有在 `READY` 时返回退出码 0；正在同步或等待入网时的非零退出码，不单独代表服务崩溃。

新版会把核心服务的就绪状态与当前启动任务分开判断。`STARTING` 可能表示部分容器已运行、其余服务正在等上游，也可能是上次启动中断。控制器运行中或前台 `up` 持锁时，先看 `usdb-node status --watch`。后台进度停滞时再用 `usdb-node controller logs --follow`。控制器失败、正在停止或无法查明状态时，按提示查看日志或状态。控制器已停止且没有正在执行的启动任务时，才按提示执行 `usdb-node up`。是否开机自启单独显示。

包含网络身份展示改进的工具，会在 `status` 中显示网络名称、`Chain ID`、节点角色、完整 genesis 哈希、P2P network ID 和 Bitcoin 数据来源。例如 `Network: usdb-testnet-v0 | Chain ID: 202608250 | Role: full`。新版分组面板默认保留网络名称、Chain ID 和角色，完整身份使用 `status --details` 或 `status --watch --details` 查看。这些信息来自当前 release 的网络配置，链 RPC 尚未启动时也能核对；它们不替代实际运行与入网检查。

`Bitcoin source: btc-mainnet` 表示本网络使用 Bitcoin 主网数据，不表示 USDB 本身是主网。`Role: full` 是普通同步验证节点；是否实际挖矿仍看 `Mining` 状态。连接其他节点前，应确认双方 USDB 网络名称、Chain ID 和 genesis 一致。

| `Overall` | 含义 | 下一步 |
| --- | --- | --- |
| `UNCONFIGURED` | 当前账号下还没有本网络配置 | 新节点按安装流程配置；已有节点先确认账号和配置路径 |
| `ACTIVATION_REQUIRED` | 新装工具与现有配置中的版本还未完成切换 | 按[升级步骤](maintenance.md#升级节点)处理 |
| `READY_TO_START` | 配置具备启动条件，节点尚未运行 | 没有启动任务时执行 `usdb-node up` |
| `PREPARATION_REQUIRED` | 身份检查需要的 chain 镜像尚未缓存，原身份尚未核验 | 没有启动任务时执行 `usdb-node up`；下载后严格核验身份，通过才启动服务 |
| `STARTING` | 正在启动、同步或等待依赖 | 观察进度；有具体失败时查日志 |
| `AWAITING_PEERS` | 数据服务已运行，入网条件尚未满足 | 查看 `usdb-node peers status` |
| `READY` | 当前节点核心运行和入网检查通过 | 日常观察；不等于本机已挖到区块或公共 Explorer 已可用 |
| `DEGRADED` | 已启动服务不健康 | 先看故障服务日志，再决定恢复操作 |
| `BLOCKED` | 配置、数据、身份或运行环境存在阻断 | 保存错误，执行 `doctor` 查明原因 |
| `SNAPSHOT_INCOMPLETE` | 旧 BH 快照流程尚未完成 | 只按对应旧版本说明恢复；不据此对 AssumeUTXO 节点运行旧快照命令 |

进度面板中的单个组件状态与这里的总体状态不是同一层级。单行 `READY`、下载 100% 或容器显示 `running`，都不代表整个节点就绪。

## 查看服务进程

包含 `top` 的工具版本支持独立查看当前网络节点的进程，不需要启动服务：

```bash
usdb-node top                        # 输出一次进程清单后退出
usdb-node top --watch                # 持续观察；Ctrl+C 只退出面板
usdb-node top --watch --refresh-secs 3
usdb-node top --json                 # 输出一次机器可读观测
usdb-node top --all                  # 也显示已结束或尚未创建的辅助任务
```

`top` 直接查询 controller、monitor 的 systemd 单元及当前节点两个 Compose 项目的容器。
它不依赖 RPC、同步就绪或内存预算检查，不启动、停止或修复服务；配置不可读时仍查询进程，配置启用状态标为未知。
标题中的 `tool` 是当前工具包版本，不代表运行容器已经切换到这个版本。

每行展示服务、管理方式、进程状态、宿主机主 PID、当前进程运行时间、重启计数、退出码以及内存使用/上限。
Docker 主 PID 可能是容器入口或监督进程，其他子进程没有逐一展开。重启计数属于当前容器或 systemd 单元，重建后可能重置。
Docker 内存使用取自 `docker stats` 的 working set；systemd 使用 cgroup 统计，二者口径不同，不能当作应用 RSS。
内存上限来自运行实例，不取资源策略的预计预算；`none` 表示 Docker 未设置内存上限，`-` 表示没有可用观测。

| 状态 | 含义 |
| --- | --- |
| `RUNNING` / `PAUSED` / `RESTARTING` | 实际进程或容器状态；不表示业务已就绪 |
| `CREATED` | 容器已创建，但未处于运行状态 |
| `EXITED` / `FAILED` | 容器已退出或 systemd 单元失败；结合退出码、信号和 OOM 标记判断 |
| `STOPPED` / `COMPLETED` | systemd 单元未运行，或一次性单元已完成且无主进程 |
| `NOT_CREATED` | 成功查询后，当前没有对应容器；不表示历史上从未运行 |
| `NOT_INSTALLED` | systemd 未找到对应单元 |
| `DISABLED` | 配置明确禁用且当前没有运行实例；禁用但仍运行的服务仍显示实际状态并提示冲突 |
| `UNKNOWN` | 查询失败或实例在采集时变化，不能据此认定已经停止 |

默认显示核心服务与可选 Ord；辅助任务运行中或异常退出时也自动显示，`--all` 展开其余辅助任务。
退出码 137 本身不是 OOM 的充分证据，只有实际观测到时才标记 `OOMKilled=true`。
Docker、systemd 查询独立失败，其他来源的有效结果仍保留。普通 `status` 因资源检查提前结束时，也可以使用 `top` 诊断进程。

JSON schema 为 `usdb-node-top:v1`；`services` 是数组，保留同名服务的多个实际容器及其 ID。
退出码 0 仅表示进程清单采集完成，即使所有服务都停止；退出码 1 表示有进程来源不可读或身份无法确认。
可选内存统计不可用时保留进程状态并显示 `-`。`--json` 与 `--watch` 互斥；这项查询不替代 `status` / `doctor` 的健康检查。

## 矿工身份与出块收益

包含矿工面板改进的工具在 `status --watch` 中增加以下信息，`--details` 展开区块 hash 和核对时间：

| 位置 | 信息 | 含义 |
| --- | --- | --- |
| 顶部 | `Miner address`、`Latest Candidate Pass` | 配置的收益地址和当前稳定 BTC 状态下选中的候选 Pass；身份显示位置固定，但候选会随状态更新 |
| `USDB chain` 下 | `Head` | 全网当前链头 hash 及区块时间距本次观测的时长；不表示本机出块 |
| `USDB chain` 下 | `Local block` | 从本机容器出块日志取得完整 hash，再通过链 RPC 核对的最近本机出块；标明当前核对结果 |
| `USDB chain` 下 | `Block income` | 该本机区块经验证的矿工发行奖励加矿工手续费收入，以 USDB 显示；不含划给 DAO 的手续费 |
| `Mining` 下 | 等级、有效能量、难度系数、BTC 高度、候选数量 | 最新状态候选的挖矿条件；不是历史工作或历史区块使用条件的替代品 |
| `Mining` 下（UIP-0018 支持版本） | configured/running gap、L/H、actual gap、原因、age/上限、Work Pass | Go 实际提交并与当前工作核对的历史选择；诊断不足时显示未知 |

顶部候选 Pass 与最近本机区块实际使用的 Pass 可能不同：区块使用其自身绑定的历史状态。
二者不同时额外显示 `Block Pass`；详细模式始终显示历史 Pass 和 BTC 高度。
支持 UIP-0018 的版本还区分正在尝试组块的 `Work Pass`；它与已经出块的 `Block Pass` 也是不同观察。
选高的 L/H 是该次组块的采样值，不是当前 Bitcoin tip。等待阶段会展示 Go 的选高/候选失败分类，
并单独保留最新资格查询结果，具体见[gap 与历史资格](mining.md#btc-anchor-gap-与历史资格)。
顶部地址、Pass 使用完整值，区块 hash 默认缩写，完整值也可用 `status --progress-json` 查看。

`Block income` 是单个区块的收入，不是账户余额、累计挖矿收入或未来收益预测。
金额按 18 位小数精确换算，不使用浮点估算。区块仍可能重组；若核对发现本机块已离开主链，显示 `orphaned` 并停止展示该块收入。
没有近期本机日志时显示 `No local seal observed`，不能据此断言该节点历史上从未出块。

工具只检查最近 200 行容器日志，watch 会在内存中保留已观察到的本机块，不扫描全链。
链头不变时最多每 15 秒采样；链头 hash 改变（包括等高重组）时重新核对主链。
收益按 hash 缓存，新查询至少间隔 15 秒，失败后退避 60 秒；附加查询总预算 6 秒，单次等待最多 2 秒。
旧版链端没有经济查询接口、历史状态已裁剪或 RPC 暂时失败时，明确显示收益不可用，不填零或按余额变化猜测。
这些附加观测失败不改变 `READY`、`ACTIVE`、挖矿授权或服务运行状态。

## 节点就绪后的独立检查

节点 `READY` 不代表矿工已经产块，也不代表 SourceDAO 已完成初始化。按节点职责分别检查：

| 职责 | 检查命令与判断 |
| --- | --- |
| 普通 full 节点 | 保持整体运行与入网正常，本地挖矿 `DISABLED` 是正常状态 |
| 矿工节点 | `usdb-node mining status` 检查挖矿状态；本地产块证据见[CPU 挖矿](mining.md#判断是否已经在挖矿) |
| SourceDAO 初始化执行节点 | `usdb-node sourcedao status` 检查最近任务结果和链上初始化状态；导出及验证单独完成 |
| 加入已有网络的节点 | 需要核对 DAO 时使用 `usdb-node sourcedao check`；本机没有部署任务不代表链上未初始化 |

SourceDAO 的 `check/status` 不发送交易，但可能拉取工具镜像、启动短时检查容器。初始化期间使用[专用进度与恢复指南](../network-admin/sourcedao.md)，不能仅凭主节点的后台 controller 状态判断初始化任务。

也可通过 [私有节点控制台](../services/control-plane.md)查看这些观测；令牌登录与独立监控进程需使用包含该功能的新版本。

## 连续观察同步

```bash
usdb-node status --watch
```

这是观察命令，不会启动或停止节点。Ctrl+C 退出面板。

Core 在已有数据库上启动也可能需要数分钟初始化，例如计算 UTXO 统计以完成 AssumeUTXO
快照验证，再重新打开 chainstate 并核验最近区块。此时 RPC 可能返回 `-28`（预热中），
包含启动阶段观测改进的工具会显示 `STARTING`、当前阶段、阶段已用时间及进程已用时间，
下游组件显示等待 Core 初始化的原因。阶段来自本次启动的日志；日志不可读或没有匹配记录时，
显示“阶段未报告”，不推断已经就绪。

UTXO 统计没有可用的细分计数，面板不会编造百分比或 ETA；最近区块核验有计数时才显示百分比。
持续没有观察到阶段或计数推进会产生独立监控告警，见[核心节点监控](monitor.md#首期规则原则)。
只有实际 RPC 就绪检查通过，下游才会按原有条件启动，日志中的“验证完成”不能替代就绪检查。

### 分组面板与详细视图

包含分组展示改进的工具按以下顺序显示；没有条目的分组会省略。r33 及此前版本仍使用旧布局。

| 分组 | 内容 |
| --- | --- |
| `◆ Attention` | 需要操作的事项，包括缺少 Seed、配置问题、故障及失联或过期观测；出现在这里不一定表示服务失败 |
| `◆ Work in progress` | 正在下载、校验、导入、同步或等待依赖的工作；启用 Ord 时单列 Bitcoin txindex 和 Ord |
| `◆ Node services` | 已就绪服务的高度与运行时间，以及独立的挖矿状态 |
| `◆ Preparation` | 已完成的快照文件准备、Bitcoin 历史验证等工作 |

主条目前的 `✓` 表示就绪或完成，`↻` 表示正在进行，`…` 表示等待，`!` 表示需要关注，`✗` 表示失败；缩进的树形行属于上一条目的说明。重定向输出或终端不支持这些符号时，使用 `[OK]`、`[RUN]`、`[WAIT]`、`[!]`、`[FAIL]` 等纯文本标记。

正常服务不再反复显示 100% 进度条；只有正在处理、且已有可信百分比的任务显示进度条。txindex 和 Ord 的百分比是**高度覆盖率**，不是剩余耗时比例；txindex 到达目标高度后仍需 Core 报告索引就绪，Ord 也需通过其依赖及规范链检查，不能仅凭 100% 判断可铸造。钱包交易能力另看底部提示。

例如 `Node READY`、`Mining ACTIVE` 与 `Ord (optional) WAITING_TXINDEX` 可以同时出现：核心节点已经工作，额外的本地铸造后端仍在准备。controller 需要更新也单独列出，不据此推断正在运行的服务已停止。

Ord 的 `committed height` 是已提交的高度。包含 Ord 观测改进的版本另外显示当前处理区块、数据库提交阶段、
提交耗时和最近读写量。一个批次完成前，高度可以保持不变；`Height coverage only` 也不代表已完成相同比例的总工作量。
判断是否卡住时结合 [Ord 索引进度与持久日志](../services/ord.md)，不要只根据高度不变就重启。

默认收起正常服务的重复说明、完整区块哈希和已跳过的辅助项；错误、等待原因、过期观测和处理命令仍保留。需要完整诊断时使用：

```bash
usdb-node status --watch --details  # 持续观察，展开正常服务的说明
usdb-node status --details          # 输出一次详细进度并退出
usdb-node status --progress-json    # 保留完整的机器可读观测字段
```

`--details` 是文本选项，不能与 `--json` 或 `--progress-json` 混用。普通 `status` 继续输出总体检查和下一步操作。`uptime` 来自进程启动时间；只有观察时间可用时标为 `observed`，不将其当作进程存活时长。

### 各同步阶段

原生启动主要经历以下工作，部分工作会重叠进行：

| 面板组件或阶段 | 正在做什么 | 怎样观察 |
| --- | --- | --- |
| `Container images`：`INSTALLING` | 准备 Bitcoin Core 和 USDB 运行镜像 | 看当前镜像组、阶段累计耗时；分层下载量见 controller 日志。需使用包含镜像进度展示改进的工具 |
| `UTXO snapshot`：下载 / 校验 | 准备启动文件 | 看字节进度和当前阶段；下载完成后仍需校验和导入 |
| `UTXO snapshot`：`WAITING` / 等待基线区块头 | 文件已准备后，等待 Core 识别快照对应的区块头 | 看文件完成提示和目标基线高度；不会因此重新下载，也无需先同步完此前所有完整区块 |
| `UTXO snapshot`：导入 | Bitcoin 导入启动数据 | 看导入状态与 Bitcoin 日志；r25 不一定有详细导入百分比 |
| `Bitcoin foreground`（旧版为 `Bitcoin`） | bitcoind 基于快照追平最新区块的前台链 | `READY` 表示前台就绪；看当前高度、目标高度及连接情况 |
| `Bitcoin background`（旧版为 `Bitcoin history` / `Core background history`） | 同一个 bitcoind 从创世块开始补齐、验证快照之前的历史 | 单独观察其高度和 `VALIDATED` 状态；这不是 balance-history 服务 |
| `balance-history` | 导入、重放、校验后提供数据服务 | 看阶段和已处理数量；重放完成后仍可能处于校验或等待服务启动 |
| `usdb-indexer` | 等待可查询的上游数据，然后继续索引 | 上游尚未可查询时等待是正常依赖关系 |
| `USDB chain` | 等待上游就绪，再连接并同步 USDB 网络 | 上游完成后看链高度与 peers 状态 |

包含持续观察改进的工具中，交互式 `usdb-node up` 使用相同的观察面板：到达 `READY` 或后台编排结束后仍继续显示，直到 Ctrl+C。观察期间出现失败会保留面板并提示检查，不会自动恢复服务。节点已经运行时再次 `up` 也可以进入观察；只想提交启动后返回终端，使用 `usdb-node up --no-watch`。JSON、非交互式调用和 `--dry-run` 不进入持续观察。r28 的原始工具会在就绪或 controller 结束后退出面板，这是旧行为，不表示节点停止。

Bitcoin 前台可以先就绪，后台历史验证继续进行。**总体可用和后台验证完成分别观察**；不要为了消除后台进度而停止验证。

新版资源策略在这段时间显示 `Resources CATCHUP`：chain 可以跟踪或出块，后台任务继续。
Core 历史、启用的 txindex/Ord、BH/indexer 和 USDB 链全部持续就绪后才进入 `steady`。
controller 在前台就绪后仍驻留管理资源；`SWITCHING` 表示正在正常停止、重配或恢复相关服务。
`status --watch` 只是观察，不发起资源切换。

包含名称改进的版本会明确区分 `Bitcoin foreground`、`Bitcoin background` 和 `Balance history`。前两项都属于 Bitcoin Core，后一项是独立的余额历史服务，从 UTXO 快照基线重放到 USDB 创世基线，再追踪稳定区块。前台 `READY`、后台 `SYNCING` 可以同时出现，此时前台行会提示后台验证尚未完成。快照尚未激活时，普通区块同步仍显示 `Bitcoin (IBD)`。

### 高度和等待条件怎么对应

各组件右侧的目标高度来自不同的上游。包含目标来源提示的版本会在默认面板中显示：

| 组件 | 目标来源 | 示例 |
| --- | --- | --- |
| Bitcoin foreground | 已知的 Bitcoin 区块头高度 | `967953 / 967961`：前台还差 8 块 |
| Bitcoin background | UTXO 快照基线高度 | `340941 / 935000`：bitcoind 后台仍在验证更早的历史 |
| Balance history | `Target: Bitcoin headers minus 10 confirmation blocks`：区块头高度减去网络要求的确认块数 | `967943 / 967951`：已处理完目前可用的稳定区块，余下部分等待 Bitcoin |
| USDB indexer | `Target: balance-history available stable height`：BH 当前已提供的稳定高度 | `967943 / 967943`：已追平 BH，可显示 `READY` |

这个例子中，BH 和 indexer 实际都处理到 `967943`，差别在于展示的目标。**Indexer READY 不代表 Bitcoin 已追到最新高度，也不单独放行 chain 启动。**如果 Bitcoin 暂不可查询，目标可能标为上次观测值、BH 自报的同步目标或不可用；手工设置的 BH 同步上限也会注明。尚未达到目标的百分比不会因四舍五入显示成 `100.00%`。

chain 尚未启动时，面板会根据本轮观测显示等待条件。例如：

```text
USDB chain WAITING
  Waiting for Bitcoin foreground: 8 blocks remaining (967953/967961)
```

其他等待条件包括快照准备、Bitcoin RPC、前台就绪检查、BH 或 indexer 就绪。包含等待提示改进的版本会并列列出本轮尚未满足的条件，避免只显示第一个错误。
这里的 `Bitcoin Core` 专指 bitcoind；chain 启动还要求 BH 和 USDB indexer 的共识就绪检查通过。
`Bitcoin Core readiness unknown: ... (timeout)` 表示本轮无法确认 Core 是否就绪，并不表示已经确认它停止同步，也不泛指整个 Bitcoin 侧服务。
全部上游检查通过后，短暂显示 `Upstream ready; waiting for controller to start USDB chain`；链初始化失败等明确错误仍优先显示。

包含 Mining 启动状态改进的工具中，chain 容器尚未创建、尚未启动、正常停止或 geth 进程尚未出现时，Mining 显示 `WAITING`，
不会仅因没有运行中的链进程就提示角色或镜像配置不匹配。具体上游等待条件仍查看 `USDB chain` 行。
异常退出、OOM、Docker 启动错误及失败的挖矿操作继续显示 `FAILED`；运行中的角色、镜像或参数不匹配仍显示 `BLOCKED`。
`WAITING` 不代表已开始挖矿，也不要求重新执行 `mining enable/disable`。

indexer 等待首次 BH 基线时，包含此改进的版本会显示具体目标及可确认的 BH 重放进度，例如：

```text
USDB indexer WAITING
  Waiting for balance-history queryable baseline 963,800; indexing has not started
  BH replay: 936,340 / 963,800; 27,460 blocks remaining
```

这里的计数属于 BH，不是 indexer 已索引的区块数。剩余 0 块后还需完成基线校验、发布；不能仅凭到达高度判断就绪。
进度来自 BH 当前进程的近期记录；旧进程记录、过期记录或服务失败时不推算当前剩余数量。

BH 首次构建基线时，RPC 要等导入、重放、校验及基线发布完成后才启动。包含提示改进的版本在确认 BH 当前进程仍处于这些阶段时，会把连接拒绝或重置解释为：

```text
USDB chain WAITING
  Waiting for balance-history baseline 963,800: replaying blocks;
  RPC starts after baseline verification and publication
```

这时继续观察 `Balance history` 的进度。`status --details` 或 `status --watch --details` 仍保留原始 RPC 探测错误；JSON 观测也保留原始诊断。若 BH 已失败、基线已发布、进度记录不属于当前进程，或出现其他 RPC 错误，面板继续显示原始错误，不把它归为基线等待。

重启已有节点也会重新检查这些启动条件，随后使用已有 chain 数据继续同步；等待本身不表示历史区块丢失，也无需清数据或重新初始化。Bitcoin 后台历史验证不属于这个前台启动门槛。r33 原始工具会笼统显示 `waiting for the USDB indexer readiness gate`，需安装并切换到包含此提示修复的工具版本后生效。

重启时，包含快照复用优化的版本会查询 Bitcoin 当前基线。如果基线已可用、原始快照文件仍存在且大小匹配，`UTXO snapshot` 会显示 `READY`，详细说明为 `Existing snapshot baseline reused; no file rescan needed`，不再重复扫描整个文件；分组面板用 `--details` 查看这条说明。后台历史验证尚未完成不影响这条复用路径。

首次导入 Bitcoin 前仍需完整校验；原文件缺失时仍会下载并校验，以供尚未完成导入的 balance-history 使用。balance-history 在需要导入时独立核对文件 SHA-256 和 UTXO 状态哈希，已完成导入的数据库则验证持久化状态后继续运行。

r27 等旧版会在 `down → up` 后重新校验本地文件，因此短暂出现 `UTXO snapshot VERIFYING`、下游服务 `WAITING`；这本身不表示重新下载、重新导入或丢失同步进度。复用优化需要更新配套节点工具与 Bitcoin 镜像后生效。

旧 BH snapshot 的 loader/registry 不是原生流程的手工补装步骤。原生面板中相应辅助项显示跳过，分组面板默认收起跳过项，并不表示安装缺少组件。

### 快照下载完成后，为什么进度条变了

快照依次经历下载文件、校验文件 SHA-256、等待基线区块头、导入 Core，以及导入后的落盘和 UTXO 状态校验。主行的百分比只表示**当前阶段**；下载完成不等于已经导入，进入新的校验或导入阶段后，其计数可以从头开始。

包含文件完成提示改进的工具，会在主行下面保留已完成的文件阶段。下载并校验完成、等待基线区块头时，显示类似：

```text
◆ Work in progress
  … UTXO snapshot     WAITING
      ├─ Waiting for baseline block header before Core import
      ├─ File: download complete (8.7GiB)
      ├─ File SHA-256: verified
      └─ Next: Core import after baseline block header 935000 is available
```

`WAITING` 表示此刻在等待依赖，不表示下载归零；旧版在进度条内显示 `waiting` 和 `--`，新版省略没有百分比的进度条。文件完成提示来自对应快照的持久化进度记录，重新打开观察窗口也能看到；记录缺失、基线不匹配或文件缺失时，不会推断为完成。查询这些提示只读取记录和文件大小，不重新扫描整个快照。

文件仍在校验时，会保留 `File: download complete`，并显示 `File SHA-256: verification in progress`。进入导入后，文件完成提示继续保留，`Progress above: Core import stage; file download is complete` 说明主行计数属于 Core 导入阶段。仅当快照准备流程完成后，组件才显示 `READY`；导入失败或结果不确定时仍显示 `FAILED` / `BLOCKED`。

等待基线区块头时，可用 `usdb-node logs --bitcoin` 查看 `Pre-synchronizing blockheaders` 等日志是否推进；区块头预同步期间，Bitcoin 主行仍可能显示 `0/0`。基线区块头可用后，启动任务会自动继续导入，不需要重新下载或手工提交导入请求。r28 的原始面板缺少上述文件完成提示，容易把阶段切换看成进度丢失。

### 快照下载中断与自动续传

包含弱网续传改进的版本，遇到超时、连接中断、临时 DNS 错误，以及 HTTP `408/429/500/502/503/504` 时，
会保留已经下载的数据并自动继续，不再因为累计断线几次就停止。重试间隔从 **15 秒**逐步延长，最多 **5 分钟**；
收到新数据后重新计算退避和无进展时间。单次网络等待超时为 60 秒，持续慢速但仍有数据到达不会因总下载时间长而中止。

重试等待期间 `UTXO snapshot` 仍显示 `INSTALLING`，保留已有字节进度，并展开：

- `Download attempt / Retries`：本次下载任务的尝试次数和已经发起的重试次数；重新启动任务后重新计数。
- `Next download retry`：下一次尝试的 UTC 时间和剩余等待秒数。超过计划时间但尚未观察到新记录时，会提示等待进度更新。
- `Last download error`：最近错误和时间；重新连接后仍保留，直到文件准备进入校验或完成阶段。
- 无进展上限：连续 **6 小时没有收到新下载字节**才暂停自动重试；有新数据到达会重置这个时间窗口。

如果达到无进展上限，状态变为 `FAILED` 并显示 `Automatic download retry paused`。
controller 不会在同一轮启动中不断重启任务来绕过这个上限。检查网络恢复后运行：

```bash
usdb-node logs --bitcoin btc-snapshot-bootstrap
usdb-node up
```

新的 `up` 会开启新的恢复窗口，从保留的断点继续，不需要先 `down` 或删除 Bitcoin 数据。
下载完成后仍须通过完整 SHA-256 校验才能导入；文件哈希、签名、TLS 校验、响应范围异常及本地磁盘错误不会盲目重试。
`load_uncertain` 等导入结果不确定状态也不适用上述下载恢复流程，需先检查 Core 导入结果。

**版本边界：** r44 的下载器每轮仅尝试 3 次，controller 对符合条件的失败任务再恢复 1 次后停止；
旧状态可能只显示 `Download attempt: 2/3`。新的长时间续传逻辑需要同时更新节点工具和 release 配套的 **Bitcoin Core 镜像**，
仅替换宿主机 CLI 不会改变容器内下载器的行为。按[升级步骤](maintenance.md#升级节点)安装包含此改进的版本即可。

### 镜像下载慢、快照还没开始时

首次 `up` 会先准备 **USDB chain / services 镜像，再准备 Bitcoin Core 镜像**，之后启动 Core 和快照准备任务。Core RPC 可用后才开始下载 UTXO 快照；不需要先追完 Bitcoin 历史区块。国内环境拉取镜像较慢时，快照在这段时间没有字节进度是正常的。

包含镜像缓存改进的工具会先检查 release 指定的精确镜像摘要（digest）。本机已有完整目标镜像时，日志显示 `Using cached image ...; no registry pull needed`，跳过该镜像的联网拉取；有旧版本镜像、只下载了部分层或无法确认缓存完整时，仍会拉取目标镜像，由 Docker 复用已有层。仅版本号相近不能作为跳过依据。Ord 未启用时不会额外拉取 Ord 专用镜像；它使用同一 services 镜像。

镜像准备期间显示 `phase=images` 和 `Container images INSTALLING`。展开信息包括：

- `Image`：当前镜像与组内序号。
- `Download observed for current image`：本次拉取已观测到的层下载字节数；Docker 没有报告所有层大小时显示 `total not reported`。切换镜像或重新尝试拉取后重新计数，不是整次升级的累计网络流量，也不包含解压后的大小。
- `Layers observed`：已观测到的层及其中已完成下载、已缓存的数量。下载完成后仍可能需要解压和登记镜像。
- `Image pull attempt`：当前镜像的拉取尝试次数；`Pull retries`：这次镜像准备中重复发起拉取的总次数，包括 controller 重启后的尝试。Docker 在单次拉取内部进行的层级重试不计入这个数字。
- `Last pull error`：最近一次错误及时间；下一次尝试开始后仍保留，便于识别反复发生的网络错误。下载链接会脱敏。准备失败时显示 `FAILED` 并保留观测记录；完成准备后清除。

`Stage elapsed` 是整个镜像准备阶段的累计耗时，同一主机本次开机内、同一 release 和配置下的重试会累计；失败后停止计时。重新打开 `status --watch` 仍可看到。此时尚未启动的 Bitcoin 和快照显示 `WAITING`，分别等待镜像准备、Core 启动，不再因为容器尚不存在而报 `invalid JSON`。镜像准备成功结束后，这一行消失，面板继续展示实际启动和同步进度。

启用本地铸造后端时，如果镜像仍在准备且容器观测确认 Bitcoin Core 或 Ord supervisor 尚未启动，对应的 `Bitcoin txindex` 或 `Ord (optional)` 行显示 `WAITING`，并解释等待原因。已经启动、异常退出、容器观测失败或镜像准备失败时，不用这个等待说明覆盖原有诊断。这只调整终端展示；`--progress-json` 中的原始观测和铸造就绪判定保持不变，并附带 `minting_startup` 说明容器是否确定尚未启动。

镜像行不估算百分比或 ETA，因为下载之外还需要解压等步骤。累计耗时增加只说明准备任务仍在运行，不能证明下载量在增长；查看进一步的下载或失败信息：

```bash
usdb-node controller logs --follow
```

如果下载量或解压日志继续变化，可以继续等待。若同一网络错误反复出现或任务已失败，按[下载问题](../troubleshooting/README.md#下载失败或校验不通过)检查。正常拉取期间不需要重复 `up`、清空 Docker 缓存或重建节点数据。

r28 及更早的工具可能只显示 `phase=bootstrap-controller`、快照 `waiting_for_core`，以及 `Native Bitcoin readiness helper returned invalid JSON`。如果同时在 controller 日志看到镜像仍在拉取，可能是 Core 容器还没创建；不能单凭这句旧提示判断 Bitcoin 数据有问题。上述展示改进需要安装包含修复的工具版本，并按[升级步骤](maintenance.md#升级节点)切换后生效。

### RPC 暂不可用时怎样读面板

包含观测状态改进的工具会区分“准备工作完成”和“当前查询是否成功”：

- `UTXO snapshot READY` 表示快照准备任务已完成。对应基线的完成记录仍有效、准备任务以成功状态退出时，即使 Core RPC 暂不可用，该行也保持完成状态；当前 Bitcoin 是否就绪看下一行。正在重新导入、准备任务失败或基线不匹配时，不沿用这个完成结论。
- `Bitcoin STALE` 表示本轮未取得新的 RPC 状态，面板暂时保留上次成功查询的前台和后台高度。`Last observed` 显示观测时间、距今秒数及上次状态，`Latest probe` 单独显示本次查询失败原因；这些旧高度不能证明现在仍在追块。
- `Core background history: STALE 844060/935000` 表示上次查到后台验证高度为 `844060`、目标为 `935000`。它与 Bitcoin 主行使用同一次旧观测，不会一处显示旧高度、另一处直接丢掉该高度。恢复查询后才显示新的 `SYNCING` 或 `VALIDATED`。
- 包含共享错误提示改进的版本会在后台行补充 `Latest probe (shared with foreground): ... (timeout)`，明确前后台因同一次 Core RPC 查询失败而暂时无法更新，并非两个独立故障。
- 连续观察只保留 **60 秒以内**的旧高度；超过时限或检测到进程重启、服务失败、基线错误后，旧值会清除。没有可用历史观测时显示 `UNAVAILABLE`，不再把一次 RPC 查询失败直接显示成 Bitcoin 正在启动。重新打开 `--watch` 不保留上一个观察窗口的高度缓存。

工具确认 Core 容器尚未创建或尚未启动时，Bitcoin 显示 `WAITING`，后台历史行显示 `WAITING for Core startup`。如果 Docker 容器查询失败，或运行中的 Core 探测失败，仍展示观测异常；如果容器启动失败，则显示 `FAILED`，不能作为正常等待忽略。

在 `status --progress-json` 中，Bitcoin 组件保留兼容字段 `state=STARTING`。遇到 `observation_unavailable=true` 时，
应结合 `display_state` 和 `progress_phase` 判断本轮情况。新版 monitor 将这类状态变化记录为 `UNAVAILABLE`。

- `rpc_timeout` 表示 Core RPC 采样超时。查看 `native_bootstrap.core.rpc_failure.method` 和 [资源历史中的探测耗时](resource-history.md#回看一次-rpc-超时)。
- `probe_timeout` 表示外层探测程序超时。先检查 Docker 响应和容器负载，无法据此定位具体 RPC。
- `initializing` 需要 Core 明确返回预热信号 `-28` 并匹配当前运行实例。一次超时不能证明进程重启。

`STALE` 和 `UNAVAILABLE` 都不代表当前服务已就绪，面板中的旧数据也不会用于放行启动或挖矿。快照 100% 表示准备任务完成，前台高度 100% 表示曾追到当时目标，都不表示后台历史验证已经结束。

如果同时看到 `controller=failed`，还需要按下方[后台任务状态](#后台任务状态)检查 controller 日志；改善观测展示不会消除实际任务失败。

## 看上去没动时如何判断

先看当前阶段是否有可靠的总量。文件校验、数据库打开、落盘或最终校验期间，不一定有百分比或 ETA。阶段进入下一步时，百分比也可能重新计算。

`Process elapsed` 表示进程已经运行多久，等待上游的时间也包括在内。ETA 只用于当前可估算的工作；目标继续增长、速度波动或没有可靠观测时，可能不显示。

如果高度、处理量或最近日志持续变化，继续观察。若长时间没有任何新进度，或同一错误反复出现，查看后台任务和对应服务日志：

```bash
usdb-node controller status
usdb-node controller logs --follow
```

退出日志观察后，可以分别查看：

```bash
usdb-node logs --bitcoin
usdb-node logs balance-history
usdb-node logs usdb-indexer
usdb-node logs usdb-chain
```

这些日志命令会持续跟随输出，每次用 Ctrl+C 退出后再运行下一条。日志中的失败阶段和时间比单个停止变化的百分比更有助于判断问题。

r25 中可能出现缺少详细进度、RPC 暂不可用时状态变化、等待上游却显示无意义高度等情况。不要把仓库中新版面板截图当作 r25 必须具有的显示，也不要仅因显示变化清理数据。见[同步或导入看起来卡住](../troubleshooting/README.md#同步或导入看起来卡住)。

## 后台任务状态

默认安装的 controller 是负责启动和同步编排的后台任务，容器运行由 Docker 维持。

包含 controller 诊断的新工具会在 `usdb-node status` 中增加 `Controller` 行，并在必要时提供 `Next actions`。r25 尚无这项完整诊断，可以使用 `usdb-node controller status` 和 `usdb-node controller logs --follow` 单独检查。

| `Controller` | 含义与操作 |
| --- | --- |
| `MISSING` | 尚未安装后台编排；使用后台启动前执行 `usdb-node controller install`。有意使用前台模式时按提示运行 `up --foreground` |
| `UPDATE_REQUIRED` | unit 与当前工具生成的配置不一致，或 systemd 尚未加载磁盘上的配置；核对后执行 `Next actions` 中的安装命令 |
| `REVIEW_REQUIRED` | 存在自定义覆盖、屏蔽、账号不匹配或无法识别的配置；先查看 `controller status`，确认自定义内容后处理 |
| `RUNNING` | 正在运行启动或运维编排；查看同步进度或 controller 日志 |
| `STOPPING` | 编排正在停止，等待当前停机操作完成 |
| `IDLE` | 当前没有编排任务；节点已经 `READY` 时可以是正常完成，不必重新安装 |
| `WAITING_FOR_SEED` | 链服务已运行，尚未配置入网 Seed；执行 `usdb-node peers add ENODE`，再用 `usdb-node peers status --watch` 查看连接和高度 |
| `MANUAL_ACTION` | 上次编排以退出码 2 要求人工处理；先看当前节点检查项，`AWAITING_PEERS` 应处理入网条件 |
| `FAILED` | 编排异常退出；按提示先查日志，再决定是否重试 `up` |
| `UNAVAILABLE` | 未取得可靠的 systemd 状态；检查 `controller status`，不能据此断定节点服务失败 |

默认 `status --watch` 会将 controller/monitor 的自启缺失、禁用或不可观测提示放入 Attention，无须加 `--details`。
节点已 READY 或 SYNCING、monitor 却已停止时，也会提示使用 `up` 恢复后台观察。
这些提示不会把健康的节点改判为 BLOCKED；有意前台运行或关闭监控的选择继续保留。

状态说明还会显示开机启动是否启用。若显示 `automatic startup after reboot is disabled`，手动 `up` 仍可启动，但不会恢复开机启动；仅在希望恢复开机启动时执行提示中的 `controller install`。该操作不会由状态查询自动执行。

包含 Seed 等待提示改进的工具，会让进度面板和普通 `status` 根据当前入网检查给出具体操作。r35 及更早的工具可能在核心服务已启动、但缺少 Seed 时以退出码 2 结束编排，systemd 因而记录为 `failed`。新版将这种情况解释为 `controller=waiting_for_seed`，直接提示添加 Seed；若节点已就绪则显示 `controller=idle`。默认面板不再将这条历史记录展示成当前故障，原始 `systemd=failed | last exit=2` 及说明可在 `status --details` 或 `status --watch --details` 查看，JSON 原始字段也保留。状态查询不会清除 systemd 记录。真实异常退出仍显示失败并提供日志检查入口。

新版编排在确认核心服务健康后，即使尚未添加 Seed，也会以成功状态结束启动，避免留下新的 systemd 失败记录；`up` 的结果为 `awaiting_seed`，总体状态仍为 `AWAITING_PEERS`，不会误报节点已入网。添加同网络、可达的 Seed 后，full 节点即可同步和验证区块，无需开启挖矿。使用 IPv6 Seed 时，先按[节点地址与连接管理](peers.md)配置对应地址族。已有 Seed、正在连接或同步时同样属于启动已完成，继续观察即可；查询失败或服务故障仍需按提示处理。旧工具还可能因 systemd 的 PATH 没有包含 `~/.local/bin`，把标准安装误报为 `REVIEW_REQUIRED`；新版会识别标准安装路径。只为处理这些旧显示问题，不需要重建数据或重启已正常同步的链。

**普通 rN 升级不要求每次重装 controller。** 稳定命令入口、配置路径和 unit 模板仍匹配时可以复用；支持的自定义超时和 `--skip-pull` 不会被误判为版本过旧。需要刷新时，提示命令保留这些选项。手工编辑或 systemd 覆盖配置需要自行核对。

包含后台服务自动检查改进的版本中，`up` 会检查 controller 和独立核心 monitor，补装缺失的 monitor、更新已识别的旧版标准模板，并确认 monitor 进程及其事件数据库已初始化（配置关闭时显示 disabled）。monitor 随工具版本升级单独重启；重复 `up` 不重启版本匹配且健康的 monitor。手动禁用的开机启动保持禁用；迁移时保留旧 observer 的开机启动设置，首次补装时沿用 controller 的设置。自定义、mask、未知模板或权限失败会明确报错，不能仅凭核心节点 `READY` 判定本次 `up` 成功。状态查询本身仍只读。

`up --json` 的 `background_services` 包含本次修复动作、monitor 运行状态及两个服务的开机启动状态。它表示启动时的进程检查结果，不保证后续采集持续正常；网页仍按快照采集时间判断过期。

`Controller` 是独立的运维检查，不改变核心服务的 `Overall` 或状态命令退出码。因此节点可能同时显示 `Overall READY` 和 controller 需要维护；监控应同时检查 `checks.controller.action_required`。JSON 中还包含 `configuration_state`、`runtime_state`、`autostart`、退出结果及建议操作。

`controller stop` 只停止编排；停止节点用 `usdb-node down`，具体区别见[日常维护](maintenance.md#停止与重新启动)。

## 自动采集

```bash
usdb-node status --json
usdb-node status --progress-json
usdb-node peers status --json
```

`status --json` 用于总体状态和下一步建议；`--progress-json` 用于分组件进度；peers 输出用于实际连接和入网状态。采集系统应允许同步期间返回非零退出码，并将正常等待与明确故障区分开。

包含观测契约改进的版本还提供 `observations`，保留 readiness blockers、容器重启/OOM
证据、链头与持久事故；完整字段与未知/过期语义见[节点观测契约与严重事故](observations.md)。

包含网络身份展示改进的工具在两种 status JSON 中增加 `network` 和 `node_role`；`network.source=release_bundle` 表明身份信息来自 release 配置。进度 JSON 的 `controller_state` 保留原始运行状态，详细诊断和展示状态见 `controller.runtime_state`、`controller.display_state`、`controller.exit_status` 和 `controller.action_required`。

需要取得本机供其他节点连接的地址，使用 `usdb-node peers enode --family ipv6`，或不指定地址族查看全部候选。包含本机地址展示改进的版本也会在 `peers status` / `--watch` 中显示 `Local P2P`，JSON 对应 `local` 字段；其状态与 `membership` 分开判断。地址生成、IPv6 配置和连接验证见[节点地址与连接管理](peers.md)。

输出和日志可能包含本机路径、节点地址等运维信息。对外提交前按[求助信息清单](../troubleshooting/README.md#需要协助时提供什么)检查。
