UIP: UIP-0019
Title: BTC Reorg Recovery for USDB Chain
Status: Draft
Type: Standards Track
Layer: CrossChain / Consensus / Validator / Recovery
Created: 2026-12-29
Requires: UIP-0000, UIP-0006, UIP-0007, UIP-0008, UIP-0009, UIP-0010, UIP-0011, UIP-0012, UIP-0013, UIP-0014
Supersedes: None
Activation: See Activation Matrix; not activated
Affected-Version-Fields: recovery_policy_version (proposed), recovery_record_schema_version (proposed), signer_set_version (proposed), payload_version / btc_anchor_policy_version (compatibility review pending)
Activation-Matrix: Section 5
Backwards-Compatibility: Section 7
Test-Cases: Section 9 and ../usdb-btc-recovery-test-vectors.md
Discussion: https://github.com/buckyos/usdb/issues/33

# UIP-0019：BTC 重组后的 USDB chain 确定性恢复

**状态声明**：Q1～Q8 已在本轮工作评审中确认为设计基线，现收敛为本 Draft。
项目组公开讨论尚未完成；本文不表示社区已批准、实现已完成或任何网络已激活。
准确编码、证据契约与部分连续事故细节仍有 Review 阻断项，见第 11 节。
本 Draft 供项目组在 #33 公开讨论；记录评审结论后，再依 UIP-0000 推进状态。

## 1. 摘要

本文定义 BTC canonical history 被替换，导致共同接受的 USDB 历史引用失效时，
USDB chain 如何保留有效前缀、取得共同授权、回退或重放、持续排除废弃分支并恢复出块。

首版采用本地 Bitcoin Core 验证、精确历史状态核对和 2-of-3 独立恢复签名。恢复记录
通过链外静态来源分发，按前驱 hash 形成有序历史。签名者不能任意选择撤销范围，
节点仍必须独立验证证据和安全目标；普通 PoW 分支选择继续作用于符合规则的区块。

依赖暂时不可用、无影响 BTC reorg 和单机数据故障走本机重试/复验/维修，不制造
全网恢复事件。整网清空或更换 genesis 不属于本文的常规恢复动作。

本文第 4～10 节给出拟议协议与实现要求；附录 A 是首版官方节点的运维验收基线。
附录中的节点数量、288 个 undo、时间目标和试运行门槛不参与普通区块有效性判断。
其他网络采用不同运维配置时仍须满足相同协议安全要求，并公布自身恢复能力。

## 2. 动机与范围

[UIP-0007](UIP-0007-usdb-consensus-profile-selector.md) 的 stable lag 和 bounded reuse
降低陈旧引用风险，但不提供不可撤销的 BTC finality。深度重组可能使已导入的
USDB block 引用无法在新 BTC canonical 历史中重放的 snapshot/system state。
仅让 fresh validator 拒绝这些区块，不能保证旧节点、重启节点和新节点一致收敛。

“深”按实际引用影响理解，不定义一个固定 BTC 深度作为停机开关。某次 reorg
只有在确证需要撤销共同接受的 USDB 后缀时，才进入共同恢复；本地 indexer epoch
变化、RPC 超时、磁盘损坏或一个 peer 的坏块均不能单独证明此条件。

本文不修改 BTC 共识，不新增 pass/energy/reward 公式，不定义动态价格或 SPV，
不涉及 BNS 业务/合约恢复。EVM 回退不能自动撤销已发生的链外业务行为。

## 3. 术语与规则所有权

| 术语 | 含义与定义来源 |
| --- | --- |
| historical state / external state | 精确身份和查询语义沿用 UIP-0006；历史版本沿用 UIP-0008 |
| selector / BTC anchor | UIP-0007 的 ProfileSelectorPayload 及父子 anchor 规则 |
| B / earliest affected block | 在固定被审计 USDB 分支上，首个有充分 BTC 重组证据证明其引用失效的区块 |
| S / safe USDB head | B 的有效父块，固定 number/hash/state_root，并证明保留前缀有效 |
| local pause | 单节点保护状态；重试、复验或维修后可以本地解除，不要求全网签名 |
| common recovery incident | 确证需要共同撤销 USDB 历史的 BTC 重组事故，不是任意单机故障 |
| recovery record / decision | 网络绑定的不可变控制记录；分离的 signature envelope 授权其确定性 decision body |
| recovery epoch | 本文的网络控制记录顺序，包含 rewind 与 authority_update；不是 BTC 重组次数 |
| upstream_reorg_epoch | 现有 indexer 数据库的本地回滚计数；不同节点可以不同，不能代替 recovery epoch |
| removed root | 经恢复决定移除的 USDB 分支根；其所有后代也不得成为 canonical |
| fresh joiner | 使用干净 USDB 验证状态或获准检查点、验证恢复历史并独立重放所需前缀的节点 |
| recovery node | 具备指定数据保留、备份、规划和重放能力的运维角色，无额外共识权重或签名权 |

EVM archive 模式表示保留历史执行状态，与让 orphan BTC 状态继续有效的
`archive-and-continue` 协议方向不是同一概念。本文采用 deterministic rewind；
保存旧分支用于审计，不赋予旧分支继续参与共识的资格。

## 4. 规范

本节的“必须/禁止”等按 UIP-0000 使用，表示拟议激活后的要求；不能据此宣称
当前客户端已实现。未冻结的 wire schema 不得用任意实现默认值替代。

### 4.1 事故分类与验证结果

| 事实 | 必须采用的处理 |
| --- | --- |
| Core 暂时降高、共同历史 hash 一致；RPC 中断或历史尚未同步 | 暂停依赖该数据的本机工作并重试，不撤销已接受历史 |
| epoch 变化或已接受状态出现未解释的 mismatch | 本机保护暂停并分析，不直接宣布 BTC 事故 |
| 完整检查证明 BTC reorg 未使保留引用失效 | 持久记录本机复验结果，重新核对门禁后继续，不新增恢复 epoch |
| 单机损坏或孤立分支可从现行规则下可验证的公共历史重建 | 单机维修/重同步，其他健康节点无需停机 |
| 确证 BTC reorg 使共同接受的 USDB 历史引用失效 | 保护暂停受影响推进，确定 B/S，等待共同恢复决定 |
| 历史不足、跨 origin 或证据冲突 | 不能验证的节点保持阻断并报告原因，不猜测回退点或自动 reset |

planner 必须区分 `VALID`、`INVALIDATED_BY_BTC_REORG` 和 `UNRESOLVED(reason)`。
单独的 state mismatch 可以来自错误版本或本机损坏，不能替代 BTC 分叉证据。
`HISTORY_NOT_AVAILABLE`、`STATE_NOT_RETAINED`、`HEIGHT_NOT_SYNCED` 不证明区块无效。

块验证区分接受、延后和拒绝。缺父块/历史或阶段不允许推进时延后，不写永久坏块
结果；已有充分证据的坏块或被持久规则移除的分支必须拒绝。一个 peer 的不可信
输入不得直接使健康节点进入共同恢复。

### 4.2 固定证据与安全目标

影响分析必须绑定网络/chain/genesis/config/registry、被审计 USDB head 和 ancestry、
BTC old/new branch 及共同祖先、选定 BTC anchor、完整历史 state references、
适用规则版本与既有恢复历史。数据必须来自可复核的一致历史，查询中途发生分叉
时不得拼接两个历史视图的响应。

首版以本地 Bitcoin Core 已验证历史和精确 BTC-side 状态重建为依据；独立来源
用于交叉检查，不能把 RPC 多数票、文件摘要或签名本身当作 BTC 共识/状态证明。
正常处理和回滚前必须保留必要旧视图材料，不能假定 canonical RPC 会永久提供它。

在固定 USDB 分支上按顺序确定首个确证失效块 B，S 必须是 B 的父块，且：

1. `B.parent_hash == S.hash`，number 关系和 S.state_root 正确。
2. 所保留前缀的完整性及其 selector/历史规则均可验证；不能只选一个较早的可查询块。
3. B 及所有后代移除，包括自身 selector 已指向新 BTC 历史的后代。
4. 其他分支按 ancestry 和失效状态身份检查；同一数字高度不构成移除依据。

例如 B=USDB 5000 首次引用被替换的 BTC 101，S=USDB 4999；不能按 BTC 回退数量
减去相同数量的 USDB blocks。validator 不得使用本机即时 BTC tip 独立选择另一个 S。
同一 BTC 分支正常延长不当然使证据失效；所绑定 anchor 被替换必须重新分析。

完整核查无影响的 `resume_verified` 是本机记录，绑定已审计 head/hash/root、原因
和新的本地 epoch 基线。不得为此虚构 B、调用任意 SetHead 或签发共同回退决定。

### 4.3 恢复记录与权限

首版控制序列支持 `rewind` 和 `authority_update` 两类记录。下表冻结逻辑内容，
准确字段名、类型、canonical bytes 和 domain 字节列为第 11 节待定项：

| 记录部分 | 必须绑定的信息 |
| --- | --- |
| 公共身份 | schema/policy version、网络/chain/genesis、BTC source/origin、适用 config/registry 及授权集合版本 |
| 公共顺序 | recovery epoch、previous decision hash；第一条绑定已信任的初始控制历史承诺 |
| rewind | incident、审计分支、BTC 证据、B/S、完整扫描范围、removed roots、BTC 状态约束、允许的重建输入及客户端能力 |
| authority_update | 新公钥集合/版本、生效顺序和新集合持有确认；不授权 EVM 回退 |
| 完整性 | evidence content hashes、decision hash 与分离签名集合；镜像地址可独立分发 |

`decision_hash` 使用 SHA-256 标识 canonical decision body；签名使用独立 recovery
domain 与成熟 Ed25519 实现。body 不包含自身 hash 或 signature envelope；同一 body
收集另一组有效签名或改变签名列表顺序，不得改变决定身份或制造冲突。

至少两把不同受信公钥的有效签名才满足 2-of-3。重复同一公钥、使用不同 key ID
指向同一公钥、无效签名和错误 purpose 均不得增加票数。恢复 key 与软件发布、
snapshot、checkpoint、price、SourceDAO key 分离；下载来源不获得改链权限。

签名者只能批准规则限定的恢复；节点必须独立复验 BTC 证据、完整前缀、B/S 和
适用范围。即使签名有效，也不得任意改余额、扩大撤销范围、更换 genesis/origin、
执行文件携带的脚本或用新经济公式解释旧高度。

授权轮换由旧集合 2-of-3 签发，新集合至少两把对同一更新作持有确认；下一条
控制记录才使用新集合。轮换不消除旧历史的可验证性，也不要求正常 EVM 停挖。
首版不自动改变门限；门限不足时恢复离线备份或进入显式治理例外，不自动降到 1-of-1。
签名者应持久记录已签 epoch/hash，避免意外双签；2-of-3 审批不等于 BFT 共识。

### 4.4 顺序、冲突与历史发现

采用新记录前必须验证完整适用前驱及当时有效授权集合。恢复控制历史独立于 EVM
持久保存，不随链头回退删除。相同决定重复应用应幂等；旧记录不能覆盖较新已采用
记录，签名有效不能使错误 previous hash 或不完整序列成立。

同 epoch 不同 body 的适用、授权有效记录不得同时采用。保存冲突证据并阻断相关
恢复；不能先到先得或按 hash 大小选择。仅涉及 authority_update 的冲突先冻结
相关授权操作；现有链历史和已采用规则无争议时，不凭空制造 BTC 事故。未授权、
错误网络或格式非法文件只拒绝该输入，不能成为全网停止推进的远端开关。

首版采用 GitHub Releases 与独立 HTTPS 静态镜像；latest 提示和 peer 声称的 epoch
仅供发现。节点验证实际记录后才提升必需历史，不能凭未经验证的高序号关闭健康节点。
网络首包绑定初始根；后续 release/checkpoint 绑定最低 epoch/hash，节点缓存完整记录。

已运行节点在缓存完整、无已知缺失决定且本地 BTC/历史验证正常时，分发失联仅告警
重试，不依赖周期性授权续签。已知必需历史缺失的节点不得继续依赖较旧规则推进。
新节点/重启入网须完成来源核对；全部来源失联时本机等待，或使用操作者明确核对
当前性的离线包，仍执行全部签名与证据校验。

该方案接受至少一个诚实、及时更新且可达的来源这一当前性假设。有效签名不证明
不存在更晚决定；不得宣称完全隔离节点始终知道最新规则。改变这一保证需要另行
评审发现机制和失联行为，不能偷偷引入会让全网依赖在线续签的服务。

### 4.5 持久分支排除与重放

已采用恢复决定的 removed roots 及全部后代必须退出有效分支集合。所有入口必须
执行同一规则：header/body、fork choice、已知块缓存、downloader、gossip、重启、
checkpoint 导入与离线重放。旧分支较高 TD、曾被接受或已在缓存中都不能豁免。

其他分支继续引用在当前恢复语义下已失效的 BTC state identity 时也必须拒绝。
同高度合法替代块可以通过完整验证，不能使用高度黑名单。未知 ancestry 延后处理，
不能误判成已在允许分支。恢复规则安装与区块最终提交须防止并发检查过期。

位于失效后缀的节点归档后回退；位于有效前缀的节点同步至 S；同高不同 hash 的
节点先核查适用性。若本地 S trie 被裁剪，可从更早有效状态重建，但最终必须到达
精确 S/hash/root，不能把 SetHead 自动回落的较早高度当作共同目标。

恢复包含完整 EVM 账户、nonce、奖励、发行、费用和 UIP-0011～0014 系统状态。
替代链重新执行交易及结算，不复用撤销区块 receipts，不用反向转账“补账”。
重新入池是重新校验后的 best-effort；RPC/日志/索引消费者应能识别 removed 边界。

fresh joiner 验证完整控制历史后，从获准有效前缀或检查点重放，并得到相同结果。
checkpoint 必须绑定网络、状态和恢复历史，文件 hash 正确不等于恢复语义正确。

### 4.6 统一状态机与崩溃一致性

| 持久 phase | 含义和退出条件 |
| --- | --- |
| NORMAL | 正常同步/验证；挖矿还需本机同步、pass 与 anchor 资格及运维启用 |
| LOCAL_PAUSED | 本机异常；修复并完整复验后回 NORMAL，确证需共同撤销历史才转 HALTED |
| HALTED | 已确证共同恢复；授权文件与本地计划通过后转 PREPARED |
| PREPARED | 计划、容量、排他权和归档就绪后转 APPLYING |
| APPLYING | 持久安装分支规则，收敛 BTC-side，按计划回退/重放，后置条件通过转 VERIFYING |
| VERIFYING | 核对目标、历史 selector、EVM/系统状态和所需独立证据，通过转 VERIFIED |
| VERIFIED | 等待既定试运行安排，不能以 READY 自动启挖 |
| PILOT | 受控出块并完整验证替代分支；达到采用的运维验收门槛后持久完成并回 NORMAL |

```mermaid
flowchart LR
    N[NORMAL] -->|本机可疑信号| L[LOCAL_PAUSED]
    L -->|修复和复验通过| N
    L -->|确证共享引用失效| H[HALTED]
    N -->|确证 BTC 事故| H
    H -->|授权和计划通过| P[PREPARED]
    P -->|归档及执行意图持久化| A[APPLYING]
    A -->|指定目标已重建| V[VERIFYING]
    V -->|独立验证通过| S[VERIFIED]
    S -->|试运行安排| T[PILOT]
    T -->|验收及完成记录持久化| N
```

phase 配合一组 blockers；RPC 恢复只解除对应依赖原因，不能清除其他冲突或事故。
故障发生在恢复过程中时保留 phase/journal，并阻断相关工作，不能覆盖成新空计划。
单个 peer 块的延后或拒绝不自动成为节点级事故。

启动先关闭启挖/普通推进，验证网络、必需控制历史、事故和 journal，再核对数据库
实际状态。归档先于破坏性修改，分支排除先于放开链导入。journal 必须绑定决定 hash、
datadir、原 head、目标、备份和步骤结果，覆盖文件与父目录持久化及排他操作。
跨组件没有天然单事务，不得只凭日志声称完成而跳过数据库后置条件。

本机 `resume_verified` 需持久审计原因、完整复验结果和新本地 epoch 基线；共同恢复
完成记录还需绑定决定、验证目标和试运行证据。重启、up、直接启动 geth 或 mining
enable 均不能绕过门禁。删除 halted.json、健康检查 READY 或容器启动成功不是恢复协议。

建议块验证的统一顺序如下；所有导入路径必须具有等价语义：

```text
validate_candidate(block):
    if intrinsically_malformed(block): REJECT
    if required_control_history_unverified: DEFER
    if known_removed_branch_or_forbidden_selector(block): REJECT
    if parent_or_membership_unknown: DEFER
    if current_phase_disallows_this_import: DEFER
    result = verify_exact_historical_selector_and_rules(block)
    if result.unresolved: DEFER
    if result.proven_invalid: REJECT
    verify_pow_and_execute_evm_and_system_rules(block)
    recheck_control_rules_under_chain_commit_lock()
    ACCEPT only if every required check succeeds
```

### 4.7 验证、试运行与再次加入

目标验证必须先于第一个试运行矿工出块；之后才有替代块供其他节点验证，不能构造
“必须先验证尚未产生的新块才能启动矿工”的循环条件。运维试运行矿工名单不是
区块白名单，不得仅因合法块来自名单外矿工而拒绝。

本机资格失败不妨碍非矿工节点恢复验证服务；单机故障也不自动要求健康节点重新
进入共同 HALTED。同一 block hash 的确定性状态分歧须查明，不能用节点多数掩盖。
完成后加入的节点验证既有控制历史与替代链，不要求全网重新试运行。

### 4.8 连续事故与超出恢复范围

BTC 再次替换固定恢复 anchor 时必须停止原计划相关推进，保留原决定、归档和实际
修改，通过显式后续决定处理；禁止修改原 epoch 的内容。后续决定须说明 supersedes
关系和实际重建路径；旧 USDB removed roots 不自动复活，控制历史不随回退删除。

若后续目标低于此前 S，新节点必须验证完整控制序列后采用当前允许的重建路径，
不能先强制执行已不可达的旧目标。曾失效 BTC state identity 如在新的 BTC 历史下
重新可用，须由后续决定明确处理，且不能因此重新引入旧 USDB removed roots。

还需覆盖一种边界：共同恢复过程中，BTC 改变只使当前恢复证据失效，而保留前缀
仍全部有效。节点不得虚构新的 B 或再次撤销有效块；它属于既有事故的续接，不是
给普通无影响 reorg 新增共同授权要求。准确续接动作编码/字段在第 11 节列为 Review
阻断项；未支持时保持该恢复暂停，不用本机自动解除绕过共同决定。

跨 bootstrap origin、历史不可重建、授权无法满足或未知组合不能自动更换网络身份。
进入明确的数据恢复/治理评审；恢复时间超标不得触发 force-unhalt 或删除唯一数据。

## 5. 激活矩阵

| Chain | Network Type | Network ID | Activation Anchor | Activation Value | Status | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| CrossChain | testnet | btc-mainnet + usdb-testnet-v1 | governance | TBD | Planned | 候选持续运行网络；身份是否沿用及采用记录须公开确定，不授权重置现有数据 |
| CrossChain | regtest | btc-regtest + TODO | governance | TBD | Planned | 测试配置显式绑定采用记录；明确网络身份后用于隔离演练，不能据测试通过声称公网已启用 |
| CrossChain | mainnet | btc-mainnet + usdb-mainnet | governance | TBD | Deferred | 不随测试网或代码发布自动激活 |

主锚点是 USDB 网络对恢复规则/初始授权根的采用记录；BTC 分支/历史身份是逐事故
证据，不是重新定义 BTC 铭文规则的激活。未列出的网络不得假定启用本 UIP。

新网络在开始持续运行前绑定规则。需要保留既有历史的网络必须经过兼容审核和
明确升级：正常运行时可以约定未来采用边界，已经停链时不能等待不可到达的高度。
chain ID、genesis、有效历史不因普通恢复改变，软件安装也不隐式完成规则采用。

采用后，恢复控制规则独立于可回退的 EVM head 持久生效；回退到采用高度之前
不能撤销授权序列或重新放行废弃分支。历史经济规则仍按 UIP-0008 的目标高度解释。
上述持久采用关系的确切 chain-config 与迁移字段，须与 UIP-0008/0009 一起冻结。

## 6. 版本影响

| 字段/对象 | 拟议影响 |
| --- | --- |
| recovery_policy_version | 新增独立共识规则能力；改变有效性/恢复历史解释时显式升级 |
| recovery_record_schema_version | 记录编码与必需字段版本；未知版本不能猜测接受 |
| signer_set_version / recovery epoch | 控制状态，不是程序版本、USDB block number 或 BTC 回滚次数 |
| UIP-0007 selector payload / btc_anchor_policy_version | 首版不计划增加 selector 字段；新增恢复有效性约束须显式版本化。是否升级现有版本族，须统一 UIP-0000/0008/0009 对 payload 重放与 anchor policy 的边界，不能仅凭布局未变就推定无需升级 |
| UIP-0006/0008 state identity、历史版本 | 沿用定义；证据接口若修改公开查询语义，须另行版本化 |
| release/checkpoint/network manifests | 新增所需控制历史与能力绑定；具体存储迁移待实现设计 |

本表不声称字段已存在于当前 ChainConfig。准确配置字段、版本兼容以及是否需要
联动已有版本族，是进入 Review 的冻结项；不能复用本地 epoch 或 rN 标签代替，
也不能预先认定仅新增 recovery_policy_version 就满足既有版本升级要求。

## 7. 向后兼容

旧客户端不理解恢复历史与持久拒绝规则，不能被视为已兼容本 UIP。受管 miner 与
validator 须在持续运行前全部升级并验收。旧节点可能继续产生其他分支，新节点
必须以验证规则拒绝无效历史，不能声称可以远程停止所有旧进程。

正常保留数据升级与事故恢复分别记录；已有已裁剪状态须重建，切换 archive 不会
补回它。未知 schema/policy、缺失前驱或不匹配数据目录均不得自动兼容。
改变授权根、清空数据库、更换 genesis 不属于普通恢复或安装脚本的隐含行为。

## 8. 安全性考虑

- **可撤销历史**：BTC 权威意味着已接受 USDB 后缀可能撤销，发布说明须解释其业务影响。
- **授权边界**：2-of-3 限制单 key 风险，但仍有拒签、合谋、双签和保管故障；不描述为纯 PoW 无信任恢复。
- **当前性边界**：静态来源可陈旧/不可达，签名不证明最新；不得把发布站变成无证据停链开关。
- **数据与实现共同故障**：共享 indexer、同盘副本或复制 S 数据库不能算独立验证；仍须历史输入与实现测试。
- **旧分支复活**：缓存、TD、检查点、直接启动 geth、控制历史回滚均需受同一门禁约束。
- **本机与全网作用域**：无效 peer 输入和单机损坏不得制造共同回退；无法验证的节点也不得为可用性跳过检查。
- **恢复中断与再次重组**：逐步记录可续跑结果；后续事故不能覆盖证据或让总停机统计重新开始。
- **范围外业务**：不承诺自动撤销链外操作，不包含 BNS 恢复方案。

## 9. 测试要求

配套 [T01～T56](../usdb-btc-recovery-test-vectors.md) 是验收规格，尚非本 UIP 实现通过报告。

| 范围 | 核心要求 |
| --- | --- |
| T01～T18 | 本机/共同事件分类、无影响自动恢复、固定 B/S、完整前缀、历史版本和证据一致性 |
| T19～T28、T53～T54 | 记录编码、2-of-3、purpose/网络隔离、幂等、授权轮换、缺失/冲突历史及静态发现边界 |
| T29～T38 | EVM/系统状态重建、裁剪目标重放、所有入口持续拒绝旧分支、并发检查与提交 |
| T39～T46 | 归档/容量/锁、SIGKILL、真实存储或 VM 掉电、门禁与矿工资格 |
| T47～T52 | 独立新节点、连续事故、控制历史与采用边界；另扩展恢复证据失效但无新 B 的续接分支 |
| T55～T56 | 附录 A 的数据窗口、RTO/RPO、真实 PoW 试运行与故障分级 |

实际验收必须固定发布源码/二进制、网络/配置/registry、真实数据规模和故障注入点。
同高度、进程健康、伪 PoW seal 或共享上游结果不能替代相应独立验收。
原型单测、完整独立演练、容量实测与生产部署必须分别报告。

## 10. 参考实现与文档边界

已有基础包括 BTC-side rollback/replay、历史 state ref、anchor 约束、本地 guard
和若干独立多节点夹具。完整恢复控制序列、可执行 planner、恢复内核、持久旧分支
拒绝与本 UIP 的节点编排尚需实现和验收，不能从已有测试推定全部完成。

| 组件 | 待落实职责 |
| --- | --- |
| balance-history / usdb-indexer | 旧新证据保留、精确历史批量复验、retention/rollback 边界及可验证重建 |
| go-ethereum | 恢复规则验证、B/S 规划、回退/重放、全部导入路径与启动的强制约束 |
| guard/runtime / usdb-node | 本机与共同作用域、归档与 journal、幂等执行、验证与启挖门禁 |
| release/checkpoint/监控 | 可信根与最低历史、镜像/缓存、阶段和原因可观测、实际采用及验收记录 |

CLI、磁盘布局、归档操作、备份排程和运行手册继续放在实施文档；本 UIP 规定必须
达到的语义。需按实际变更更新 RPC、history/checkpoint、regtest/world-sim 和激活
测试；任何代码合并或 release 发布均不自动使本 UIP 进入 Final 或激活。

## 11. 待定问题与项目组公开讨论

Q1～Q8 是本次草案采用的工作基线，不等于项目组公开评审已经结束。以下项须在
进入 Review/冻结网络合同前取得明确结果，不能用默认参数掩盖：

| ID | 待冻结/讨论项 | 必需产物 |
| --- | --- | --- |
| R01 | decision/evidence schema、canonical bytes、domain、整数/未知字段、hash/signature envelope 与轮换持有确认 | 准确字段表及 Go/Rust/工具字节级 golden vectors |
| R02 | BTC 分叉及完整保留前缀的证据契约，跨组件一致查询与最小保留输入 | 可重复的 planner fixtures、缺失/矛盾证据拒绝规则 |
| R03 | supersession 组合、BTC 返回旧分支、原安全前缀仍有效但恢复证据失效的续接 | 明确动作/字段及不虚构 B、不复活旧 USDB 根的测试 |
| R04 | recovery policy 的 chain-config 绑定、既有 payload/anchor 版本升级边界、持久采用语义、最低客户端能力与已有数据迁移 | 与 UIP-0000/0008/0009 对齐的版本、配置/激活矩阵和兼容测试 |
| R05 | 三名保管人、镜像维护责任、官方节点故障域、运维放行责任和升级窗口 | 可审计网络采用与运维记录；不把身份占位当作已部署 |
| R06 | 附录 A 时间/容量目标能否在目标机器与实际数据规模达标 | 独立热/冷恢复、备份恢复、真实 PoW 和掉电报告 |

公开讨论至少说明并征求意见：BTC 导致的历史可撤销性；本机与共同恢复边界；
2-of-3 的治理权限；静态分发当前性假设；连续事故；已有网络采用及旧客户端行为；
数据成本和故障恢复承诺。BNS 不作为本 UIP 的上线依赖。

建议流程：先核对本 Draft 与配套向量 → 在 #33 或明确关联的公开讨论中发布草案链接
和上述议题 → 记录异议、结论及修改 → 满足冻结条件后推进 Review/Last Call/Final →
以独立网络采用记录激活。草案公开发布不表示讨论已通过。

## 附录 A：首版官方测试网运维验收基线（不属于区块共识）

Q7～Q8 已确认以下起始预算，性能尚未实测；正式发布合同须通过目标硬件演练。
细节与测量口径见[数据保留与恢复验收](../usdb-btc-recovery-retention-and-acceptance.md)。

| 项目 | 已确认基线 |
| --- | --- |
| A/B | 官方两台正常挖矿节点兼任恢复节点，独立 BTC-side 数据、archive EVM 状态、两个故障域；不新增共识角色 |
| F | 测试/演练和实际共同恢复时按需启动独立重放环境；预备基线、工具和启动流程，验收结束可停止 |
| archive 含义 | 挖矿启用与 state-mode 独立；保留更多历史 EVM 状态，但不自动满足 undo、备份、证据和已有历史完整性要求 |
| 生命周期历史 | BTC-side origin 起的可重放历史、USDB genesis 起的有效历史、恢复控制记录与事故分支档案长期保留 |
| 热 undo | BH 至少 288 个已提交高度的完整 undo，按实际 retained floor 判断；不是 finality 或共识深度上限 |
| 备份 | 每日一致性备份，7 日/4 周轮换，origin 基线长期保留并有独立存储副本 |
| 恢复目标 | 本机信号后 60 秒保护；授权可取得后热恢复 6 小时；普通单次热路径总停链 24 小时；合规基线冷重建 48 小时 |
| RPO | 至少一套完整副本/输入仍在的故障模型下，有效前缀零丢失；协议撤销范围另报 |
| 启挖前 | A/B/F 核对同一 S 的 hash/root/system state/selector 和恢复历史；F 实际重放，不复制本次 S 结果充数 |
| 试运行一段 | 一名矿工至少 10 个有效块且健康观察 10 分钟，再加入第二名矿工 |
| 普通放行 | 至少 100 个最终 canonical 替代块 AND 连续 60 分钟健康观察 AND 两次实际 BTC anchor 前进；两名矿工均实际产块 |
| 放行责任 | 当班负责人通过工具核对报告并执行既有授权，不再发起一轮 2-of-3；不能跳过门禁或改 S |
| 后续观察 | 放行后加强监控 24 小时；非必需 follower 故障按单机修复处理 |

普通参与者可使用 full 模式，不要求全网 archive。F 不必常驻，但从零 Bitcoin IBD
不属于热恢复时间预算；首次上线演练包含 genesis 重放，日常事故可使用事前独立
审计、早于 S 的获准检查点，并明确其信任起点。任何时间目标超标都不能放宽验证。

## 附录 B：基线决策与材料索引

| 决策 | 本 UIP 位置 |
| --- | --- |
| Q1：BTC 权威与有效前缀 | 4.2、4.5 |
| Q2：自动/本机/共同恢复边界 | 4.1、4.6、4.7 |
| Q3：证据与确定性计划 | 4.2、R02 |
| Q4：授权和轮换 | 4.3、4.4 |
| Q5：恢复历史发现及连续事故 | 4.4、4.8、R03 |
| Q6：客户端采用与兼容 | 5、6、7、R04 |
| Q7：保留与时间目标 | 附录 A、R06 |
| Q8：独立验证与试运行 | 4.6、4.7、附录 A |

配套材料：[原设计](../usdb-btc-deep-reorg-recovery-design.md)、
[决策记录与扩展状态机](../usdb-btc-recovery-review.md)、
[Q4～Q6 首版方案](../usdb-btc-recovery-testnet-policy.md)、
[Q7～Q8 运维验收](../usdb-btc-recovery-retention-and-acceptance.md)、
[T01～T56 测试向量](../usdb-btc-recovery-test-vectors.md)。
这些材料保留实施细节与推导背景，不再分别定义另一套恢复协议。
