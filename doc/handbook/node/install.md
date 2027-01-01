# 安装普通节点并加入测试网

[返回手册首页](../README.md) · 上一步：[环境与主机准备](requirements.md)

适用范围：全新 Linux 主机上的 AssumeUTXO 发布包、`full` 节点、加入已有测试网。已有配置的节点按[日常维护](maintenance.md)操作；需要修改配置时，支持编辑的新版工具可在停机后重新运行 [`setup`](maintenance.md#编辑已有配置)。

**先检查[版本页](../networks/testnet.md#版本与验证范围)，使用网络运维方指定版本。** r28 已确认安装和首次配置通过；同步和入网仍按本页逐项确认。r28 的 IPv6 配置方式与包含新向导提示的版本有所不同，见第 4 步。

## 1. 确认安装输入

准备好满足环境要求的机器、管理员终端和已挂载的数据盘。包含默认 Seed 功能的发布包会提供同网入网地址；旧版本或自定义入口需要向网络运维方取得 Seed。

从[测试网资料](../networks/testnet.md)取得指定安装版本及其 Release 页面。该版本应明确支持本页的启动方式，并已解决首次配置问题。

## 2. 下载并安装节点工具

打开第 1 步选定的 Release 页面，找到 **Release-bound installer**，复制其中的完整命令。新版标准新装使用管理员终端，旧版本及已有部署使用原运维账号。

例如，使用 [r33 Release](https://github.com/buckyos/usdb/releases/tag/usdb-testnet-v0-r33) 的入口，一行即可执行，并显示最外层脚本的下载进度：

```bash
bash <(curl -fL https://github.com/buckyos/usdb/releases/download/usdb-testnet-v0-r33/install-usdb-testnet-v0-r33.sh)
```

每个 Release 的命令都已绑定对应版本，安装器自动完成下载和校验。安装其他版本时，直接复制该版本页面中的命令。下载失败或校验不通过时，按[下载故障](../troubleshooting/README.md#下载失败或校验不通过)处理。

用户只需下载并执行这个小入口。后续安装器和工具包的下载、重试、校验及临时文件清理由入口脚本内部处理，不需要在命令行填写一组参数。`-fL` 保留最外层 curl 进度，原命令中的 `-s` 会隐藏它。

包含安装进度改进的版本，会先显示当前 release 和安装器下载，再显示五个阶段：下载 manifest、校验 manifest、下载工具包、校验并解压、安装工具与命令入口。每次下载都显示文件名；curl 表格中的 `Received` 是已下载量、`Speed` 是速度，时间列用于观察耗时和预计剩余时间。没有取得文件总量时，百分比和剩余时间可能不可用；字节数为零时仍可能在连接、重定向或等待服务器响应。进度写入 stderr，保存安装日志时应同时记录 stdout 和 stderr。

新版入口脚本内部的下载连接超时为 20 秒；持续 60 秒传输速度不足 1 字节/秒时会中止本次传输。临时 HTTP 错误、超时和连接拒绝最多重试 3 次，重试期间会显示提示；最终失败会指出文件、错误码和累计耗时。校验失败不会继续解压或安装。

**r33 及此前的安装器内部仍是静默下载。** 上面的命令能显示第一层安装脚本下载，但后续完整阶段提示需使用包含改进的新 release；仅将旧命令中的 `-fsSL` 换成 `-fL` 不会改变旧安装器内部行为。

### 选择运行账号

包含专用账号支持的 Release 在校验完成后自动选择运行账号。旧版安装器仍使用当前账号，执行上面的历史版本示例前请先确认该版本的部署方式。

- **标准新装**由管理员运行发布页命令。检查即将创建或复用的 `usdb`、UID、HOME 及授权范围。Docker 组拥有主机级控制权。确认后才准备依赖、授权和预置 systemd 服务。默认拒绝，非交互部署经审阅后可追加 `--yes-prepare-usdb`。
- **原账号升级**由原账号运行。安装器检查当前 HOME 的标准配置、未完成升级记录和系统服务归属。旧部署不自动迁移。新版专用服务需要更新监控版本时，由管理员重新运行发布入口。安装器保留现有自启状态和运行中的进程。
- **手动部署**可显式传 `--operator current`。指定 `--install-root` 或 `--bin-dir` 也保留当前账号模式。多账号、定制服务、非标准路径或只有前台进程时，请先核对原配置。安装器不会搜索其他普通用户的私有目录或修改数据盘权限。

**可选的日志权限**　标准专用账号安装默认不新增日志权限，升级保留原选择。仅当监控报告 `JOURNAL_PERMISSION` 且允许监控进程读取完整系统日志时，由管理员在新版发布安装命令末尾追加 `--monitor-journal enable`。用 `--monitor-journal disable` 撤销服务附加组。变更后需重启已运行的监控，详见[监控服务的日志权限](monitor.md#监控服务的日志权限)。

新装后先进入专用账号的登录环境，再执行安装器给出的节点命令。

```bash
sudo -iu usdb
id
echo "$HOME"
```

确认当前用户和 HOME 与安装结果一致。已有部署在原账号下继续执行。

```bash
export PATH="${HOME}/.local/bin:${PATH}"
usdb-node --help
```

**完成标志**：能看到 `usdb-node` 命令帮助。此时还没有生成节点配置或启动同步。专用服务会在首次 `setup` 后启用自启。若新登录终端找不到命令，见[命令找不到](../troubleshooting/README.md#找不到-usdb-node-命令)。

包含版本查询功能的新版工具，安装后还可执行 `usdb-node version` 确认发布号与安装路径，不必先完成 setup。输出含义见[查看安装版本](maintenance.md#查看安装版本)。

已有节点安装新包时，命令入口也会立即切换，但服务镜像配置和运行中的容器不会自动更新。
同网络换版走[升级节点](maintenance.md#升级节点)；切换 v0/v1 等不同网络时，先看[跨网络设置与旧自启处理](upgrade.md#安装工具激活版本与切换网络)。

包含安装建议分流的版本，会读取当前账号的本地配置，只展示适用的后续操作：无标准配置时提示首次设置；
已有目标网络或其他网络配置时提示 `upgrade-plan`；发现未完成升级时优先显示原操作的恢复预览。
多个旧网络优先同类网络，再按 vN 数值选择最新候选，同时显示其他来源的 `--node-env` 选择命令。
安装后的建议只读取本地配置，不会执行所列命令。配置读取失败不会撤销已成功的工具安装，应先按提示检查配置。

## 3. 准备主机软件

```bash
usdb-node prepare-host
```

专用账号下这一步用于复检依赖和 Docker 权限。检查未通过时，回到管理员终端处理报错。旧部署可以按提示从原运维账号执行安装。

首次准备主机时，如果工具刚把账号加入 Docker 组，**当前终端仍保留登录时的旧权限**。这时安装和账号授权可能已经完成，但还不能在这个终端继续启动节点。新版会显示 `DOCKER_SESSION_REFRESH_REQUIRED`，暂停操作；旧版可能同时显示 `FAIL Docker access` 和 `PASS Docker user`，含义相同。

专用账号退出旧 shell 后重新执行 `sudo -iu usdb`，其他账号重新登录后执行以下命令。

```bash
export PATH="${HOME}/.local/bin:${PATH}"
usdb-node host check
```

希望保留当前 SSH 连接时，可以执行 `newgrp docker`，然后在它打开的新 shell 中运行 `usdb-node host check`。执行 `exit` 会回到旧 shell；其他已经打开的终端不会因此获得新权限。

检查通过后，尚未配置节点的用户继续第 4 步 `setup`；已经完成 `setup` 的用户直接继续第 5 步 `doctor` 和 `up`。**仅刷新会话不需要重装软件、重复配置或重启机器。** 如果还有其他 `FAIL` 项，按提示一并处理。已有 Docker 权限的会话无需此步骤。

**完成标志**：主机检查通过，当前账号可以访问 Docker。新会话仍提示权限问题时，见[Docker 权限](../troubleshooting/README.md#docker-权限或主机检查失败)。

需要通过 IPv6 入网时，还要核对[双栈准备检查](requirements.md#双栈准备检查)。`P2P_IPV4_FALLBACK` 表示自动配置会使用 IPv4；基础依赖通过后仍需先处理这项网络问题。

## 4. 配置节点

```bash
usdb-node setup
```

按向导逐项确认：

| 向导项目 | 普通加入节点的选择 |
| --- | --- |
| `Host data root` | 先查看默认目录所在文件系统的总容量、剩余空间和要求，再填写数据目录，例如 `/data/usdb`。空间不足会要求重新输入，不能跳过；保留 Bitcoin 后重装填写原数据根目录 |
| `Node role` | `full` |
| `Seed enode(s)` | 包含默认 Seed 功能的版本会先显示入口列表，回车或输入 `default` 使用它；也可填写自定义完整地址，多条以逗号分隔。输入 `none` 明确不配置 Seed |
| `Storage resource profile`（包含资源档位改进的版本） | 默认 `auto`；HDD 提示采用 `slow-disk`，也可手选。详见[磁盘与内存策略](resources.md) |
| `Node memory budget percent` | 默认 90%，可选 80%～90%；整套节点共享该预算，系统至少预留 4 GiB |
| `USDB P2P address family`（包含向导改进的版本） | 默认 `auto`；明确需要 IPv6 时选 `dual`（双栈）或 `ipv6`。所选模式不满足主机条件时，按提示修复 |
| `Provide full Explorer support` | 普通节点选 `n`；专用查询节点应在首次同步前另行规划 |
| `Enable local minting backend`（包含此改进的版本） | 默认 `n`；选 `y` 使用 Ord 推荐配置并提前开启 Bitcoin txindex，检查基础节点之外至少 **300 GiB** 的额外空间。全新数据部署时总容量和可用空间均需 **1.5 TiB + 300 GiB**；参见[机器要求](requirements.md#启用-ord-时的额外资源) |
| `Accept inbound Bitcoin peers` | 默认 `n`，不影响 Bitcoin 出站同步 |
| `Manage this host firewall ... UFW` | 专用账号使用外部防火墙，由管理员维护。旧账号有 UFW 管理权限时可选 `y` 并确认 SSH 服务端口 |
| 原生启动提示 | 显示 `Native AssumeUTXO bootstrap`，无需选择旧 BH 快照或填写下载地址 |
| `Write this node configuration` | 核对目录、角色及网络暴露后确认写入 |

工具会生成私有凭据、保存配置，并启用后台管理服务。专用账号只获得本网络 bootstrap 和 monitor 两个单元的指定 systemctl 操作权限。该授权不包括修改服务定义、管理防火墙、执行需要 root 的离线升级或卸载。旧部署保留原有 sudo 流程。

包含配置总览功能的版本，完成向导后可用 `usdb-node config` 查看全部已保存选项，或用 `config --json` 导出脱敏结果。
查看配置无需重新执行 setup；命令区别见[查看已保存的配置](maintenance.md#查看已保存的配置)。

包含后台防火墙修复的版本在选择 managed UFW 时，还会为当前账号和网络安装一条只允许读取 UFW 状态的 sudo 规则。
因此 controller 可以在 SSH 断开或机器重启后继续校验防火墙；修改防火墙仍需要正常 sudo 认证。
旧版本升级后，`usdb-node up` 会自动补齐这项权限，可能提示输入一次密码，无需额外执行 `controller install`。
遇到 `FIREWALL_INSPECTION_REQUIRED` 时参见[后台防火墙检查失败](../troubleshooting/README.md#后台防火墙检查失败)。

目录容量预览、循环重选和保留 Bitcoin 数据的空间折抵适用于包含此改进的新版本。
空间不足时可以改选已挂载的数据盘，或释放空间后重新输入同一路径；按 `Ctrl+C` 可退出。
选择启用 Ord 后会再次检查额外空间，不足时也需重选。具体容量与复用规则见[数据盘要求](requirements.md#保留-bitcoin-数据后的空间要求)。

默认 Seed 功能需使用包含此改进的新发布包；旧版本仍需手动填写地址，留空后再用 `peers add` 补充。
新版本的空输入表示采用提示中的默认选择，明确不配置请填 `none`。配置的入口仍需实际可达；
保存成功不表示已经连通或同步完成。

**r28 及此前的向导没有地址族交互项，摘要中的 `USDB P2P: public TCP/UDP 31303` 只说明端口。** 首次部署且需要双栈时，使用以下命令代替上面的普通 `setup`；主机检查应先通过：

```bash
read -r -p 'This node stable IPv6 address: ' USDB_NODE_IPV6
usdb-node setup --p2p-ip-family dual --advertise-ipv6 "$USDB_NODE_IPV6"
```

包含向导改进的版本会在确认写入前列出 `requested`、最终 `family`、公告地址及自动回退原因。看到 `P2P_IPV6_SEED_UNREACHABLE` 时，说明当前 IPv4 链容器无法连接填写的 IPv6 Seed；取消写入并修复，或取得可达的 IPv4 Seed。`auto` 只选择并保存一次，主机 IPv6 后来恢复也不会自动切换。

已经完成 `setup` 的节点按[已部署节点修改地址族](peers.md#已部署节点修改地址族)处理，不重新执行配置向导。

**完成标志**：向导正常结束，显示后续检查和启动命令。出现 `node is already configured` 时，不删除配置重新开始；按[已有配置](../troubleshooting/README.md#提示已有配置)处理。

## 5. 检查并启动

包含身份保护功能的版本需要先明确选择 P2P 身份。全新节点执行：

```bash
usdb-node identity status
usdb-node identity create --execute
```

创建需要输入显示的确认短语。已有有效身份时跳过创建；升级、跨网络切换或重装希望沿用旧公钥时，
按[管理 P2P 节点身份](identity.md)显式恢复旧 key。`setup` 和 `up` 不会自动生成替代身份。

然后执行：

```bash
usdb-node doctor
```

这是启动前检查。没有下载镜像或原生启动文件在此阶段可以是正常情况，后续 `up` 会准备。存在失败项时先处理；使用 external 防火墙的节点还需自行确认端口规则。

包含分组报告改进的版本会先显示版本、网络、Chain ID、角色和检查结论，再列出 `Needs attention`、各组详情及 `Next steps`。先处理顶部的 `FAIL` / `WAIT` 项；`Not checked` 表示前面被阻断，后续项目尚未检查。`PASSED WITH NOTES` 表示没有阻断，但仍需阅读提醒。详见[如何阅读 doctor 报告](../troubleshooting/README.md#如何阅读-doctor-报告)。

检查通过后执行：

```bash
usdb-node up
```

后台任务会拉取镜像、准备启动数据并按条件启动各服务。终端显示进度，首次同步可能持续很久。**Ctrl+C 只退出观察，SSH 中断也不会取消后台任务。** 不需要一直保持当前连接。

包含持续观察改进的工具在同步完成后也会保持面板，直到 Ctrl+C；如需提交启动后立即返回终端，使用 `usdb-node up --no-watch`。r28 的原始工具会在就绪后自动退出面板，节点仍继续运行。具体行为见[状态与同步进度](status.md#连续观察同步)。

重新连接后观察：

```bash
usdb-node status --watch
```

遇到等待或失败时，先按[状态与同步进度](status.md)判断当前阶段，不连续重启节点。

## 6. 补充 Seed 并确认入网

如果向导已采用默认 Seed 或填写了自定义地址，直接查看连接状态，无需重复添加：

```bash
usdb-node peers status --watch
```

如果还没有 Seed，向网络运维方取得地址，然后退出观察并执行：

```bash
read -r -p 'Seed enode: ' USDB_SEED_ENODE
usdb-node peers check "$USDB_SEED_ENODE" && usdb-node peers add "$USDB_SEED_ENODE"
usdb-node peers status --watch
```

`peers check` 需要配套的新节点工具和链镜像，详情见[添加前诊断 Seed](peers.md#添加前诊断-seed)。
旧版没有此命令时仍可直接 `peers add`；保存配置成功不代表地址已经可达。

通过 IPv6 入网时，先按[节点地址与连接管理](peers.md)核对双方链容器的 IPv6 能力。首节点使用 `usdb-node peers enode --family ipv6` 导出可分享地址；不要直接复制带 `127.0.0.1` 的原始 enode。

可以在上游同步期间补充 Seed。运行中的链应用新配置时会有短暂 RPC/P2P 中断；节点同步数据保留。命令返回任务已提交或配置 `APPLIED`，还需要继续观察实际连接。

`AWAITING_PEERS` 表示数据服务已经运行但尚未确认入网；处理连接问题即可，不需要重下启动文件。普通加入节点不使用 `--first-node`。

## 7. 确认部署结果

退出观察后分别执行：

```bash
usdb-node status
usdb-node peers status
```

基本完成条件：

- `status` 的 `Overall` 为 `READY`，没有未处理的核心服务阻断。
- `peers status` 显示实际连接，加入状态为 `READY / CONNECTED`，当前没有报告链同步。
- 安装的网络与指定测试网一致；链高度继续跟随网络。若需正式接入验收，再与网络运维方核对共同高度的区块哈希。

`CONNECTED` 是基本连接观测，不单独证明已经追到全网最新高度。Bitcoin 前台就绪后，后台历史验证仍可能继续；保持节点运行并在进度面板观察它。

此时节点角色仍为 `full`，不会自动挖矿，也不需要重复初始化已有网络的 SourceDAO。需要参与挖矿时继续阅读[CPU 挖矿](mining.md)；网络初始化负责人在链开始出块后执行[SourceDAO 初始化与验证](../network-admin/sourcedao.md)。日常操作见[日常维护](maintenance.md)。
