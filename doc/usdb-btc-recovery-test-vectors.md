# BTC 深重组恢复测试向量（评审规格）

Status: Draft for Discussion, Not Executed
Updated: 2026-12-29

配套 [UIP-0019 Draft](UIP/UIP-0019-btc-reorg-recovery.md)、
[决策与统一状态机](usdb-btc-recovery-review.md)和[原设计](usdb-btc-deep-reorg-recovery-design.md)。
这里的向量是拟议实现的验收输入与预期，**不是已实现测试或通过报告**。全部 hash、
state ref 和签名身份为符号占位，不是可导入网络的真实字节。待证据/准确编码冻结后，需要
生成固定 seed 的真实 BTC regtest/USDB fixture 以及跨语言编码 golden vectors。

2026-12-29 范围确认：Q1～Q8 已成为设计基线。T06/T08/T09/T14 按用户明确的
本地暂停/共同恢复边界更新；Q4～Q6 见[首版方案](usdb-btc-recovery-testnet-policy.md)。
Q7～Q8 的[保留与验收参数](usdb-btc-recovery-retention-and-acceptance.md)已确认预算，仍待实测；项目组公开讨论尚未完成。

## 1. 共同 fixture 与断言

### 1.1 分支与节点

```text
BTC old: ... -> A100 -> X101 -> X102 -> X103 -> ...
BTC new: ... -> A100 -> N101 -> N102 -> N103 -> ...
USDB old: ... -> U4999 -> U5000 -> U5001 -> U5002
selectors:       A100      X101      X102      N103
USDB new: ... -> U4999 -> V5000 -> V5001 -> ...
selectors:       A100      N101      N102
```

U5002 表示“自身 selector 可在新 BTC 分支复验，但祖先失效”的后代测试情形，
不要求它已在当前 guard 下成功出块。补齐 BTC tip 后，选定 anchor 必须满足该 fixture
的 stable lag；不能用刚出现的 N103 冒充可查询 stable state。其他 PoW/anchor age/
历史 activation 规则默认构造为有效，除非向量明确变更。

- 网络 `NetA=(network_id, chain_id, genesis G, config C, registry R)`；`NetB` 身份不同。
- 基准事故 `I1`：U5000 为首个失效块 B，目标 S=`(4999,U4999,RootS)`。
- 决定 `R1`：epoch=1，prev=网络信任根指定的初始恢复承诺，action=rewind；固定 I1 的完整证据。
  `DHash1` 表示 decision body 的 hash，不把签名 envelope 字节当成决定身份。
- `R2`：epoch=2，prev=DHash1；其动作必须明确适用范围以及与 R1 的关系。
- 节点 Nold 位于 U5002；Nlow 位于有效 U4998；Nfresh 为干净 USDB 数据库；
  Nfork 在 4999 高度拥有不同 hash W4999。本地 indexer epoch 可分别为 7、3、0、9。
- `Hsafe` 为一条全部引用 A100 或更早有效状态的受审计 USDB 分支，用于无影响恢复。
  它满足 anchor age 限制，不借无限重复旧 anchor 绕过 UIP-0007。

### 1.2 共用不变量

每条向量都断言下列事项；表内只写额外的差异：

1. 未验证计划不改变 canonical head、账户、系统状态或挖矿许可。事故不能因重启/READY 消失。
2. `DEFER/UNRESOLVED` 不写永久 bad-block 结果；已确证废弃分支不能因缓存命中而被接受。
3. 断言具体 phase、blocker、head/hash/root、决定 hash/epoch、本地 epoch 基线和 mining gate。
4. 保存输入、证据、扫描范围、执行 journal、预期/实际结果；不记录私钥或 RPC 凭据。
5. 下表“恢复至 S”均指精确 hash/root 和完整验证，而非只有高度一致。
6. 正常推进的前提是可信恢复历史已满足冻结的发现/时效策略；未冻结策略的边界见 T53..T56。

测试层级：`U`=纯逻辑/编码，`I`=真实数据库与进程集成，`E`=独立 BTC-side 和 USDB
节点端到端，`P`=真实断电/VM 掉电与容量测试。层级是未来归属建议。

## 2. 日常输入与停机分类

| ID | 前置状态与输入 | 预期状态、动作和关键断言 | 决策 / 层级 |
| --- | --- | --- | --- |
| T01 | NORMAL；Core 重启，tip 暂时降低，共同前缀 hash 全部相同 | NORMAL + DEPENDENCY_WAIT；保留所有提交状态，不生成 R1；Core 恢复且复验通过后解除该 blocker | D02 / I |
| T02 | NORMAL；本地必需 indexer RPC 超时或 HEIGHT_NOT_SYNCED；另测恢复阶段已同时存在 ARTIFACT_CONFLICT | 暂停依赖它的推进，不把已接受块标记无效；重试成功只解除 DEPENDENCY_WAIT，同时存在的冲突仍阻断 | D02 / I |
| T03 | NORMAL；peer 发来历史暂不可查询的一个块，本地现有链正常 | 仅 DEFER 该块；节点 phase 不变，不创建事故；补齐历史后重新验证 | D02 / U,I |
| T04 | NORMAL；普通 USDB PoW 分叉，两分支 selector 均有效 | 按既有合法 fork choice；不触发 BTC 恢复文件，不修改 network epoch | D02、D07 / I |
| T05 | NORMAL；真实 BTC reorg 未进入已暴露稳定历史，本地 epoch 未变，已接受引用不受影响 | BTC-side 正常处理；无事故则不要求人为制造恢复决定；保持原 USDB 历史 | D02 / I,E |
| T06 | NORMAL；本地 epoch 7→8，Hsafe 的所有引用经完整检查仍有效 | LOCAL_PAUSED→本地 resume_verified→NORMAL；无网络签名/新 epoch，其他节点继续运行；须完整复验且原因已解决，不能仅凭 READY 清除记录 | D02、D03 / I,E |
| T07 | NORMAL；I1 发生，已接受 U5000 引用失效 | 持久 HALTED，关闭挖矿/普通导入；报告 B=U5000、S=U4999，尚不执行回退 | D01..D04 / I,E |
| T08 | 已接受状态出现 SYSTEM_STATE_ID_MISMATCH，但 BTC 共同历史未改变 | LOCAL_PAUSED + LOCAL_INTEGRITY_FAILURE 或 EVIDENCE_INCOMPLETE；本机修复/重建并复验，不宣告全网事故；健康节点继续运行 | D02、D04 / U,I |
| T09 | NORMAL；本地 epoch 7→2，或 indexer 数据目录身份换成另一实例 | 持久 LOCAL_PAUSED 并检查数据库身份/历史；不能将 epoch 降低解释为更少事故后自动放行；修复复验后本地解除，无全网 epoch | D02、D06 / I |
| T10 | NORMAL；peer 提交格式坏块或完整历史下可证无效的 selector | REJECT 该块；本地健康节点不进入 HALTED，也不因 peer 故意发坏输入解除既有门禁 | D02 / U,I |

## 3. 确定性规划与证据边界

| ID | 前置状态与输入 | 预期状态、动作和关键断言 | 决策 / 层级 |
| --- | --- | --- | --- |
| T11 | HALTED；完整 I1，分别使用不同当前 BTC tip 但相同固定证据运行 planner | 两次计划同样给出 B/S、扫描范围和决定内容；不以本机即时 tip 选择不同安全块 | D03、D04 / U,I |
| T12 | HALTED；U5002 引用 N103，自身状态可复验 | 仍把 U5000..U5002 整个后缀列为 removed；不能保留失效祖先的后代 | D03、D07 / U,I |
| T13 | HALTED；只能取得 U4999，无法证明更早受影响区间是否完整 | UNRESOLVED/EVIDENCE_INCOMPLETE；不以“最后可查询块”生成可执行计划 | D03、D12 / U,I |
| T14 | LOCAL_PAUSED；Hsafe 完整有效，已核对其头 H；含旧版 guard 仅因 epoch 变化遗留 latch 的变体 | 本地 action=resume_verified，目标=H；没有 B，不调用 SetHead；保留复验/维修记录并更新本机基线后回 NORMAL，不要求全网签名；原始 latch 不能直接删除当作成功 | D02、D03、D08 / U,I |
| T15 | planner 查询批次中 N101 又被替换，响应来自两个 BTC 分支 | 拒绝混合证据，计划 blocked；重新固定输入，不能拼接出貌似完整扫描 | D04 / I |
| T16 | PREPARED；本地 head/datadir/适用恢复历史变更，或固定 BTC anchor 被替换 | apply 前阻断为 PLAN_STALE/BTC_EVIDENCE_CHANGED；无破坏性写入；仅同分支 BTC tip 延长且其他绑定不变的对照样例可继续 | D04、D08 / U,I |
| T17 | I1 跨过 BTC-side bootstrap origin，或必需旧分支/prevout/状态数据已不可取得 | DATA_UNRECOVERABLE；报告缺失边界，保持停机；不自动改变 bootstrap、network 或 genesis | D12 / I,E |
| T18 | 固定历史跨 registry/公式激活边界 | 按每个 selector 对应历史版本复验；用当前进程常量替代的实现必须失败；不支持版本则阻断而非宣告旧块无效 | D04、D11 / U,I |

## 4. 恢复文件、授权与顺序

| ID | 前置状态与输入 | 预期状态、动作和关键断言 | 决策 / 层级 |
| --- | --- | --- | --- |
| T19 | HALTED；R1 授权、证据、计划和能力均有效 | 转 PREPARED；记录 DHash1、计划和数据目录；head/root 尚不变、mining=false | D05、D08 / U,I |
| T20 | 任意 phase；NetB、错 genesis/registry、未知必需版本、重复 key、缺字段、错误 B.parent/S | 拒绝输入/计划；原 head、有效恢复记录和阶段不被覆盖；错误网络垃圾不触发全局停机 | D04..D06 / U |
| T21 | NORMAL 或 HALTED；签名无效、未授权 signer、门限不足 | 拒绝输入；NORMAL 不因该文件停机，HALTED 不解除。具体字节和门限用 Q4 冻结后的 fixture | D05 / U |
| T22 | 已应用 R1；重复 R1，或同一 decision body 携带另一有效签名集合/顺序 | 决定身份仍为 DHash1；复验后幂等，不重复回退、不再次递增 epoch、不伪报 conflict | D06、D08 / U,I |
| T23 | 两份网络适用且授权有效的 epoch=1 文件，decision body 不同 | 保留证据并设置 ARTIFACT_CONFLICT，关闭推进；先到先得、hash 大小和下载源优先级均不能解决冲突 | D05、D06 / U,I |
| T24 | 上述第二份文件签名无效或属于 NetB | 只拒绝第二份，不覆盖 R1 或触发 ARTIFACT_CONFLICT | D05、D06 / U,I |
| T25 | 必需历史已知为 R2，但节点只有 R2 无 R1，或 prev hash 错误；另测任意 peer 声称有更高 epoch | 已知必需历史缺失时 RECOVERY_HISTORY_MISSING 并取回前驱；授权需前驱才能判断时延后，不把未知 key 直接判伪造；错误前驱拒绝文件。单凭 peer 宣称更高 epoch 不关闭健康节点 | D06 / U,I,E |
| T26 | R1 签名有效，但选择 U4998 为 S，或将无关合法分支也标为 removed | 本地证据验证不通过；授权不能扩大改链权限，head 不变 | D03、D05、D07 / U,I |
| T27 | 恢复文件引用的证据下载失败、摘要不符或内容不足以验证 | 缺数据则保持等待；摘要错误拒绝该材料；签名或摘要本身不能替代实际证据 | D04、D05、D12 / U,I |
| T28 | 恢复授权已轮换，旧 key 签新决定；或拿 checkpoint/price 签名充当恢复签名 | 按生效顺序/授权 purpose 拒绝；rotation、撤销边界与离线节点补齐规则待 Q4 的真实字节向量 | D05、D06 / U,E |

## 5. 回退、重放与旧分支拒绝

| ID | 前置状态与输入 | 预期状态、动作和关键断言 | 决策 / 层级 |
| --- | --- | --- | --- |
| T29 | Nold、R1、完整归档及恢复数据 | APPLYING→VERIFYING；最终 S/RootS 与独立重放一致，旧 U5000+ 留作审计；阶段完成前不启挖 | D08、D09 / I,E |
| T30 | Nlow 位于 U4998，收到 R1 | 不按数字高度盲目回退；同步有效前缀到精确 S，并执行同样的历史/分支约束 | D03、D06 / I,E |
| T31 | Nfork 位于 W4999，number 与 S 相同但 hash 不同 | 不宣称已到 S；检查共同祖先和分支适用性，生成匹配计划或阻断；不能直接标记 VERIFIED | D03、D04 / I,E |
| T32 | S trie 已裁剪，但 U4900 的获准状态及有效历史完整；底层 SetHead 回到 4900 | 重放到 U4999/RootS 后才通过；不能将 4900 记录为全网目标。缺重放数据的对照样例保持阻断 | D09、D12 / I,E |
| T33 | R1 后从 header/body、已知块缓存、downloader、gossip、fork choice 分别输入 U5000/后代，赋予更高 TD | 所有路径拒绝；重启后同样拒绝；不能只保护 CLI 或只封禁 U5002 tip | D07 / U,I,E |
| T34 | 另一 USDB 分支根不等于 U5000，但其 selector 引用 X101；对照合法 V5000 引用 N101 | 前者按失效 BTC state identity 拒绝；后者通过完整验证可接受，不能把高度 5000 全部拉黑 | D07 / U,I,E |
| T35 | R1 后，BTC-side RPC 暂时不可用；再次输入已知 removed 块 U5000 | 已有持久拒绝规则足以 REJECT U5000；普通待验证块仍 DEFER，不能因 RPC 失败放过旧分支 | D02、D07 / U,I |
| T36 | U5000+ 含转账、nonce 变化、奖励、fee split、issued supply 与 UIP-0011..0014 状态变更 | S 的全 EVM root/系统槽与基准一致；替代链重新执行并生成 receipts；旧交易不保证全部成功或顺序相同 | D09 / I,E |
| T37 | 从 checkpoint 启动，checkpoint 包含 U5000 状态或缺少必需恢复历史绑定 | 拒绝将其作为可用 canonical 恢复点；对照合规前缀 checkpoint 可验证后重放；不能仅信文件校验和 | D06、D07、D09 / I,E |
| T38 | 已验证普通块但尚未提交；另一线程安装 R1 拒绝规则 | 链锁内重验适用规则；被 R1 排除的块不能以先前验证缓存提交成为 canonical | D07、D08 / I |

## 6. 中断、运维门禁和试运行

| ID | 前置状态与输入 | 预期状态、动作和关键断言 | 决策 / 层级 |
| --- | --- | --- | --- |
| T39 | PREPARED；归档校验失败、空间不足、锁被占用，分别注入 | 保持门禁，报告具体 blocker；无 canonical 回退，不能写成功记录 | D08、D12 / I,P |
| T40 | 在“记录 intent、归档完成、安装拒绝规则、回退提交、写 step result”每个边界前后 SIGKILL | 每个注入点单独重启；恢复阶段/journal 与数据库核对；同 R1 可续跑，旧分支不能短暂开放，无重复破坏性操作 | D08 / I |
| T41 | 与 T40 相同关键边界执行 VM 掉电/宿主存储故障演练 | 检查持久化与 fsync 顺序；不能用 SIGKILL 通过代替。写入失败或 journal 损坏时关闭门禁 | D08 / P |
| T42 | HALTED 或 APPLYING；restart/up/mining enable，或绕开 wrapper 直接启动 geth | 未完成恢复时不能挖矿或接受已废弃分支；客户端启动门禁必须独立于 shell wrapper 生效 | D07、D08、D10 / I,E |
| T43 | 目标 root 校验不符，或独立重放发现 retained selector 不一致 | VERIFYING + VERIFY_FAILED；不转 VERIFIED/PILOT；保存差异，禁止通过“多数节点一样”掩盖本地验证错误 | D09、D10 / I,E |
| T44 | VERIFIED；试运行决定已加载，1 台指定矿工先产 V5000，其他验证者随后接收 | PILOT 按完整规则验证 V5000，避免等待尚未产生的块导致死锁；未加载决定者 DEFER 后重试；合规非名单矿工块不能仅因名单被拒绝 | D10 / I,E |
| T45 | PILOT 结束；在 completion 持久化、guard 基线更新、打开 gate 之间逐点中断 | 重启先复验记录与本机 epoch；未满足全部条件则继续暂停；保留原事故，不靠删除 halted.json 达成成功 | D06、D08、D10 / I |
| T46 | 目标验证成功，但矿工原 pass 因 BTC reorg 消失、被消费或不再合格；另有非矿工节点 | 节点可完成验证/同步；该矿工启挖拒绝并给出资格原因；非矿工不因没有 pass 被阻止恢复验证服务 | D09、D10 / I,E |

## 7. 新节点、连续事故与激活

| ID | 前置状态与输入 | 预期状态、动作和关键断言 | 决策 / 层级 |
| --- | --- | --- | --- |
| T47 | Nold、Nlow、Nfresh 的 local epoch 各不相同；共享可信 R1 和独立 BTC-side 栈 | 最终 S 和替代链 hash/root/系统状态相同；network epoch=1/DHash1 一致，本地 epoch 不要求相等 | D06、D09、D10 / E |
| T48 | 节点离线跨 R1/R2，两者正向目标均可达，网络已经恢复出块；重新加入 | 补齐并验证完整决定序列和适用规则，再按计划重建；验证已有替代链与本机完成条件，不要求全网重新试运行；不只下载最后 JSON，不擦除旧拒绝规则 | D06、D10 / E |
| T49 | APPLYING、VERIFIED、PILOT 各阶段第二次 BTC reorg 使 R1 anchor 失效；含返回 X 分支、保留前缀仍有效而没有新 B 的变体 | 阻断并保留 R1/journal；显式后续决定指定路径，不改原 epoch 或清空旧拒绝规则；无新 B 不得伪造 B/重复回退，续接编码未冻结时保持该恢复暂停（UIP-0019 R03） | D04、D06、D08 / I,E |
| T50 | R2 的目标早于 R1 的 S，R1 正向目标已失效，Nfresh 从零加入 | 仍验证 R1/R2 完整控制历史；按经批准 supersession 规则重建，不能强制先执行不可达 R1 目标或删除 R1；具体组合未实现/冻结时保持 blocked | D06、D12 / E |
| T51 | 升级前客户端或恢复能力不足客户端尝试加载已启用网络/旧分支 | 支持门禁的客户端明确拒绝启动/继续；新客户端拒绝旧分支。不能以此声称能阻止完全未升级客户端另行出块 | D07、D11 / I,E |
| T52 | 已停链网络要求在未来高度激活恢复；对照启动前已绑定恢复规则的新网络 | 前者报告不可到达的激活条件、不得假装等待即可解决；须获准的独立激活决定。后者按既定网络配置加载，不改变 genesis | D11 / U,E |

## 8. 决策冻结后补齐的参数和字节向量

这些项目不能只靠当前符号 fixture 给出最终通过结论；未冻结即为上线阻断项。

| ID | 需要补齐的输入 | 必须验证的预期边界 | 待定项 / 层级 |
| --- | --- | --- | --- |
| T53 | 可信 manifest 最低 epoch/hash、静态双源发现、缓存与启动核对、失联边界 | 已知缺历史时关闭受影响推进；正常节点缓存完整且 BTC 验证正常时，双源失联不触发全网停机；旧签名不证明最新，验证已接受当前性假设的边界 | Q5 / U,E |
| T54 | canonical decision body、domain、真实签名、公钥集合、threshold 与 rotation fixtures | 跨语言输出完全相同的 bytes/hash；字段顺序、数字范围、重复 key、签名列表、不同 purpose、threshold 边界和撤销生效顺序有明确接受/拒绝结果 | Q4 / U |
| T55 | 已确认预算：288 热 undo、7 日/4 周备份、磁盘峰值、6h 热/48h 冷恢复及有效前缀 RPO；尚未实测 | 测窗口内/288/289 与缺 undo，配置扩大不伪装历史已补齐；实际恢复独立备份并计全流程耗时；超预算不得跳过验证；区分协议撤销、有效数据损失和故障模型 | Q3、Q7 / E,P |
| T56 | 已确认预算：官方矿工 A/B 兼任恢复节点，F 按需重放；100 canonical 块 AND 连续 60 分钟 AND 两次 anchor 前进，两名矿工实际出块 | 单独未满足任一条件均不 NORMAL；验证共同 P 和真实 PoW，窗口中断后重计；本机故障仅阻断相关节点/验收扩容，确证 BTC 影响才走共同恢复；当班负责人不能越过门禁 | Q8 / E |

## 9. 覆盖与执行顺序

| 决策 | 核心向量 |
| --- | --- |
| D01 | T07、T12、T29、T36 |
| D02 | T01..T10、T14、T35 |
| D03 | T07、T11..T14、T26、T30..T32 |
| D04 | T11、T13、T15..T20、T26..T27、T49 |
| D05 | T19..T24、T26..T28、T54 |
| D06 | T09、T22..T25、T28、T37、T45、T47..T50、T53 |
| D07 | T04、T12、T26、T33..T35、T37..T38、T42、T51 |
| D08 | T14、T16、T19、T22、T29、T38..T42、T45、T49 |
| D09 | T29、T32、T36..T37、T43、T46..T47 |
| D10 | T42..T48、T56 |
| D11 | T18、T51..T52 |
| D12 | T13、T17、T27、T32、T39、T50、T55 |

落地顺序：先把 T01..T18 做成只读分类/planner 的固定 fixture；再补 T19..T38 的
授权与恢复内核；随后实现 T39..T52 的中断和多节点演练。T53..T56 的参数/格式在对应
决策冻结后加入上述层级，不能留作上线后的“补充项”。

每次实际执行报告必须列出源 revision、network/config/registry identity、真实 fixture
摘要、节点拓扑、故障注入点、逐条结果与证据位置。共享同一 indexer 的多个 geth
不算独立 BTC-side 验证；只核对高度、进程存活或已有节点结果不构成 fresh joiner 验收。
