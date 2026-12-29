# BTC 深重组恢复：决策与统一状态机评审稿

Document Type: Recovery Protocol Review
Status: Draft for Discussion, Non-Normative
Updated: 2026-12-29
Discussion: https://github.com/buckyos/usdb/issues/33

本文是[恢复设计与实施计划](usdb-btc-deep-reorg-recovery-design.md)的 M0 评审补充，
配套[测试向量](usdb-btc-recovery-test-vectors.md)。Q1～Q8 已收敛到
[UIP-0019 Draft](UIP/UIP-0019-btc-reorg-recovery.md)，以其作为后续协议主稿；
本文保留决策记录和扩展状态机。工作基线确认不等于项目组公开讨论已完成，
也不表示协议已实现/激活或本文可直接作为线上操作手册。

## 1. 范围、依据与尚未达成的共识

**用户已明确的范围**：USDB 测试网启动后按正式网络尝试持续运行，保留有效历史；
整网清空、更换 genesis 不作为常规恢复。BNS 及其合约由独立负责人处理，不进入本轮依赖。
本轮产物是决策、状态机和验收规格，不包含恢复代码、网络配置变更或上线授权。

**2026-12-29 已确认的设计基线**：用户认可 Q1～Q3，并明确只有确证 BTC 重组导致
需要撤销的已接受 USDB 引用时，才进入共同的链历史恢复。RPC 故障、索引落后、
本机损坏或完整检查后没有引用失效的 BTC reorg，优先自动恢复或单机维修，不要求
全网停机/签发恢复文件。下文据此区分 LOCAL_PAUSED 与 HALTED；实际生效仍需 UIP
和实现验收。Q4～Q6 随后也获用户认可为设计基线，具体保管人、镜像和升级窗口后续
落实，见[首版测试网方案](usdb-btc-recovery-testnet-policy.md)。Q7～Q8 也已确认：
官方两台矿工兼任 archive 恢复节点，F 在测试/恢复阶段按需启动；数据保留、RTO
和试运行预算见[验收基线](usdb-btc-recovery-retention-and-acceptance.md)，仍待实测。

**讨论依据**：[issue #33](https://github.com/buckyos/usdb/issues/33) 正文截至
2026-10-24 仍为评审稿；[2026-07-31 的评论](https://github.com/buckyos/usdb/issues/33#issuecomment-5146098302)
要求常见情况自动恢复、严重冲突停链，并维护跨 UIP 的输入—验证—状态伪代码。
该评论本身不构成协议批准。BTC canonical history 优先与 deterministic rewind 已在
本次工作讨论中成为设计基线；UIP-0007 的 archive/rewind 二选一仍需后续规范修订收敛。

**实现依据**：本轮核对 USDB `f2b9f97c22ecc849263a898ef3ecff417b6b5572`、
go-ethereum `e055f0f364af8b7c95d6a7ceb00ba9a89be7bd71` 的本地源码；不代表已部署版本。

| 已有基础 | 尚缺的统一能力 |
| --- | --- |
| BH 识别 Core 暂时降高且共同前缀相同；BTC-side rollback/replay | 在旧视图被替换前持久保存足够的事故证据 |
| indexer 精确历史 state ref、UIP-0006 查询与 mismatch/unavailable 错误 | 跨 BTC 与 USDB 分支的完整影响分析及可执行计划 |
| 本地 `upstream_reorg_epoch`；guard 检测变化并持久写 `halted.json`；runtime 停止 geth | 网络恢复序列、授权验证、断点恢复和受控解除停机 |
| UIP-0007 父子 anchor 单调、同高身份一致、bounded reuse | 对已接受历史的回退、持久分支拒绝与 fresh joiner 收敛 |

guard 的 epoch 变化是事故信号，不是 USDB 区块已经失效的证明。其现有保护不得在
恢复规则落地前仅为实现“自动恢复”而放宽。本文状态机是目标行为，不描述已有 CLI。

## 2. 关键决策登记表

Q1～Q8 已确认为工作设计基线；准确字段/字节格式、网络采用参数与性能证据仍待冻结。
这不等于协议已激活。Q 编号对应第 8 节。

| ID | 建议决策与边界 | 待讨论依赖 |
| --- | --- | --- |
| D01 | BTC canonical history 决定 BTC-side 经济状态；失效引用使 USDB 后缀可撤销。旧分支仅作审计档案。 | Q1 |
| D02 | 分开处理单机依赖/完整性问题与确证 BTC 重组导致的共享历史失效；前者自动恢复或本机维修，后者才进入共同链恢复。 | Q2、Q3 |
| D03 | 在固定旧分支上取首个确证失效块 B，安全目标 S 为其有效父块；完整证明保留前缀。无失效块时 `resume_verified` 仅为本地复验完成记录，不新增网络恢复 epoch。 | Q1、Q2 |
| D04 | planner 固定网络、旧 USDB 分支、BTC 分支证据、registry、规则版本和扫描范围；相同输入得到相同计划。证据变化使计划失效。 | Q3 |
| D05 | 对确证需撤销共享 USDB 历史的 BTC 重组，用显式授权文件恢复；节点仍独立验证证据。单机暂停不因持久记录存在就变成全网授权事件。 | Q2、Q4 |
| D06 | 网络恢复决定按 epoch/previous hash 排序，幂等应用，拒绝冲突；本地 indexer epoch 独立。新节点和离线节点补齐必需历史。 | Q4、Q5 |
| D07 | 拒绝受影响分支根及其后代，也拒绝其他分支对已确证失效 BTC 状态的引用；所有导入与 fork-choice 路径一致执行。 | Q1、Q6 |
| D08 | 归档、持久规则安装、回退/重放、验证、启用依次执行；持久 journal、排他锁与启动门禁覆盖中断。 | Q7 |
| D09 | 恢复完整 EVM 和系统状态；旧 receipts 不复用，交易重新验证。裁剪后的重建起点不能改变指定安全目标。 | Q7 |
| D10 | 先验证安全目标，再验证少量矿工产生的替代分支，最后逐步恢复；挖矿还必须通过当前 pass/anchor 资格检查。 | Q8 |
| D11 | 首次启用恢复协议与每次事故恢复分别授权；固定客户端能力和网络规则，不通过升级包偷偷改变历史有效性。 | Q6 |
| D12 | 历史不足、跨 bootstrap origin、无法确定恢复历史或证据冲突时保持阻断；单独评审数据恢复或迁移。 | Q3、Q5、Q7 |

## 3. 输入、判定结果与安全目标

### 3.1 输入是事件，判定不能只靠事件名

| 输入 | 需要检查的事实 | 目标行为 |
| --- | --- | --- |
| 收到新的 USDB block/header | 适用恢复历史、父块、被拒绝分支、历史 selector、PoW/EVM 规则 | 有效则按阶段导入；缺证据则延后；确证无效则拒绝 |
| BTC tip 降低或 RPC 中断 | 共同历史哈希是否改变、是否只是未同步 | 暂停依赖该数据的工作，保留已提交历史；不制造失效区块 |
| BTC 分支改变或本地 reorg epoch 改变 | 是否影响已经接受的 USDB selector；epoch 回退还需核查数据库身份 | 本机进入 LOCAL_PAUSED 并分析；不能直接计算回退点或宣布全网事故 |
| 发现已接受 selector 无法复验 | canonical BTC 分叉证据是否完整，是否为本地损坏/版本错误 | 本机暂停；确证需撤销共享历史才进入 HALTED，否则维修/补数据后复验 |
| 收到恢复文件 | 来源授权、适用网络、顺序、证据、分支和规则能力 | 验证后准备；不可信输入只拒绝该输入，不能使健康节点停机 |
| 服务恢复、进程重启、请求启挖 | 持久阶段、阻断原因、当前依赖和恢复结果 | 恢复原阶段或重试；已有事故不得绕过 |

对 peer 提供的一个坏块或不可查询块的处理，不自动升级为全节点事故。
只有本地依赖健康、已接受历史、可信的必需恢复历史等事实触发节点级门禁。
单节点损坏或孤立分支可通过当前规则下完整验证的公共历史重建时，应单机修复；
不为这台机器制造共同回退点。无法验证的节点仍须保护性暂停，其他健康节点继续运行。

### 3.2 规划结果与区块验证结果分开

planner 对固定历史的检查输出：

- `VALID`：历史身份和对应规则均可复验。
- `INVALIDATED_BY_BTC_REORG`：BTC canonical mismatch 及其派生影响均有证据。
- `UNRESOLVED(reason)`：缺历史、尚未同步、版本不支持、证据矛盾或未解释的损坏。
  其中缺数据等对应原设计的 `unavailable`；该分类不修改 UIP-0006 RPC 错误码。

块验证输出 `ACCEPT`、`DEFER(reason)` 或 `REJECT(reason)`。阶段不允许推进属于
`DEFER`，不是永久坏块。被既定恢复规则拒绝的分支、格式错误或已有完整证据的无效块，
不能因为某个无关 RPC 超时而变成可接受。未知父块须先取父块，不凭高度推断其分支。

`HISTORY_NOT_AVAILABLE`、`STATE_NOT_RETAINED`、`HEIGHT_NOT_SYNCED` 等不证明区块无效。
`SYSTEM_STATE_ID_MISMATCH` 也不能单独证明 BTC reorg。peer 块与完整、正确历史不符时
可以拒绝该块；若相同差异涉及本地已接受历史，进入事故核查，不能静默删链。

### 3.3 计划的确定性边界

规划至少固定以下逻辑输入；Q3/Q4 方向已确认，实际编码见 UIP-0019 的 R01/R02：

```text
network_identity = network_id, chain_id, genesis_hash, config/registry bindings
usdb_scope       = audited_head(number, hash), branch ancestry, scan bounds
btc_evidence     = common_ancestor, old/new branch identities, selected anchor,
                   canonical-validation evidence, historical state references
rules            = recovery_policy_version, historical activation records
history          = required recovery epoch/hash and applicable decisions
```

按旧 USDB 分支顺序扫描，证明所有保留块的 selector 与状态有效。可以用可验证索引
缩小扫描范围，但不能用“找到一个可查询块”替代范围完整性。以下两种结果的作用域不同：

| 动作 | 证据与目标 | 对不同节点的含义 |
| --- | --- | --- |
| `rewind` | B 是首个确证失效块；`B.parent_hash == S.hash`；固定 S 的 number/hash/state_root | 位于失效后缀的节点归档并回退；位于有效前缀的节点同步到 S；其他分支先检查祖先与适用性 |
| `resume_verified`（本地） | 全部受审计前缀有效；固定保留头 H 的 number/hash/state_root；没有 B | 记录本机复验与 epoch 基线后继续，不新增全网决定、不虚构回退点、不调用 SetHead |

例：BTC 共同祖先为 100，USDB 第 5000 块首次引用旧 BTC 101，则 B=5000、S=4999。
5000 及其后代全部退出 canonical chain；后代即使已经引用新 BTC 状态也不例外。
在另一 USDB 分支上首个失效块可能不同，不能把“5000”变成全网高度黑名单。

扫描尚有 `UNRESOLVED`、保留前缀不可证明或目标 root 不一致时，计划只能是 blocked。
apply 前重新核对计划绑定的 head、数据目录、恢复历史和 BTC 证据；查询期间重组不得
混用新旧响应。BTC tip 在同一分支正常延长不当然使计划失效，已绑定 anchor 被替换则必须失效。

## 4. 统一状态机

### 4.1 持久阶段与阻断原因

采用一个持久 `phase` 加一组 `blockers`，避免每个恢复阶段都复制一套“等待/失败”状态。
表中的 `blocker` 表示其中一项原因，可以同时存在多项；RPC 恢复只能解除对应依赖等待，
不能覆盖或清除授权冲突等原因。阻断不清除阶段、事故或已经完成的 journal；全部相关
阻断解除后才允许重试原阶段。

| phase | 允许的工作 | 进入下一阶段的条件 |
| --- | --- | --- |
| `NORMAL` | 正常同步、验证；满足门禁后挖矿 | 本机可疑信号转 LOCAL_PAUSED；已确证需共同恢复则转 HALTED |
| `LOCAL_PAUSED` | 本机只读诊断、重试或维修；不要求其他节点停机 | 完整复验无影响/维修完成后回 NORMAL；确证共享历史受 BTC 重组影响才转 HALTED |
| `HALTED` | 已确证需要共同链历史恢复；核定范围并等待共同决定 | 适用恢复文件和本地计划全部通过后转 PREPARED |
| `PREPARED` | 校验容量、归档与恢复输入，取得排他锁 | 持久记录执行意图、归档可验证、恢复规则可安装后转 APPLYING |
| `APPLYING` | 在门禁下安装分支约束、收敛 BTC-side、回退/重放至目标 | 每项后置条件已持久记录后转 VERIFYING |
| `VERIFYING` | 核对目标 hash/root、系统状态和历史 selector；收集独立验证结果 | 本地验证完成且进入试运行所需证据齐全后转 VERIFIED |
| `VERIFIED` | 保持安全目标，等待试运行协调 | 记录试运行决定与本机角色后转 PILOT |
| `PILOT` | 验证替代分支；指定矿工满足资格时试挖 | 达到 Q8 约定门槛，持久完成结果与启用门禁后转 NORMAL |

`NORMAL` 不等于正在挖矿；全新节点尚未同步也处于 NORMAL 的同步流程，其启挖门禁关闭。
`PREPARED` 等状态不是只靠某个文件存在就成立，必须可复核对应后置条件。

| blocker | 可自动重试的范围 |
| --- | --- |
| `DEPENDENCY_WAIT` | RPC/同步恢复后重验原任务；不能解除 HALTED 事故；LOCAL_PAUSED 须完成本机复验才退出 |
| `EVIDENCE_INCOMPLETE` / `DATA_UNRECOVERABLE` | 补齐并验证数据；跨 origin 或无法恢复转人工评审 |
| `AUTHORIZATION_MISSING` / `RECOVERY_HISTORY_MISSING` | 取得可信授权/历史；不得从任意 peer 的 epoch 猜测 |
| `ARTIFACT_CONFLICT` / `BTC_EVIDENCE_CHANGED` | 需显式解决冲突或后续 superseding 决定 |
| `PLAN_STALE` / `UNSUPPORTED_RULE` | 重做计划或升级至获准能力后复验 |
| `LOCAL_INTEGRITY_FAILURE` / `APPLY_FAILED` / `VERIFY_FAILED` | 修复原因并从 journal 核对后重试，不能直接恢复出块 |

节点级 blocker 存在时关闭挖矿和普通 canonical 推进；仅允许满足独立前置条件的
诊断、下载、归档或受控重建。单个 peer 块的 `DEFER` 不自动设置节点级 blocker。

```mermaid
flowchart LR
    N[NORMAL] -->|本机可疑信号| L[LOCAL_PAUSED]
    L -->|完整复验或维修通过| N
    L -->|确证需撤销共享历史| H[HALTED]
    N -->|确证 BTC 重组影响| H
    H -->|授权与计划通过| P[PREPARED]
    P -->|执行意图与归档就绪| A[APPLYING]
    A -->|到达指定目标| V[VERIFYING]
    V -->|验证完成| S[VERIFIED]
    S -->|试运行决定| T[PILOT]
    T -->|观察通过且完成记录持久化| N
```

图中任一阶段遇到阻断都保留原阶段；恢复期间 BTC 证据失效时关闭所有推进门禁，
保留当前修改和 journal，不能把新计划当作第一次恢复从头覆盖。重启同样恢复原阶段。

### 4.2 输入—状态—动作表

| 当前状态/输入 | 结果 | 持久与推进要求 |
| --- | --- | --- |
| NORMAL / Core 暂时降高，前缀相同 | NORMAL + DEPENDENCY_WAIT | 不回退、不新增 network epoch；恢复后重验依赖 |
| NORMAL / 无关 peer 块缺历史或格式错 | 原状态；分别 DEFER 或 REJECT | 不因远端坏输入写本地事故 |
| NORMAL / 本地 epoch 变化、已接受历史有无法解释的差异 | LOCAL_PAUSED | 关闭本机推进门禁并持久诊断记录；不宣布全网事故 |
| LOCAL_PAUSED / 完整分析证明无引用失效 | 本地 resume_verified 后回 NORMAL | 原因已修复、恢复历史已核对、head/证据未变才更新本机基线；不需共同签名 |
| LOCAL_PAUSED / 确证需共同撤销历史，找到 B | HALTED，形成 rewind 候选 | 保留前缀须完整；不先 SetHead，等待授权与本地复验 |
| HALTED / 缺历史或证据冲突 | HALTED + 对应 blocker | 不产出可执行计划 |
| NORMAL / 获知可信的必需新恢复决定 | 关闭推进，核对适用性并进入本机恢复流程 | 不能仅凭当前 BTC-side READY 忽略离线期间的事故 |
| 任意 / 不可信或错误网络的恢复文件 | 拒绝该输入，原状态不变 | 不覆盖有效文件，不设置全局 conflict |
| 任意 / 两份授权有效且适用的同 epoch 不同 rewind 决定 | 当前 phase + ARTIFACT_CONFLICT | 停止受影响推进、保存两份证据；不能先到先得或自动选更高 hash |
| PREPARED..PILOT / 固定 BTC anchor 失效 | 原 phase + BTC_EVIDENCE_CHANGED | 后续决定显式 supersede；不改写原 epoch |
| APPLYING / 重复 apply 或重启 | 原阶段继续或复验已完成步骤 | hash/datadir/目标必须相同；不重复破坏性操作 |
| VERIFIED / 收到有效试运行块但未加载试运行决定 | DEFER，保持 VERIFIED | 同一决定可先加载再验证；不因尚未协调永久拉黑区块 |
| PILOT / 试运行块验证失败 | 拒绝该块 | 仅坏 peer 块不终止全网试运行；本地预期 root 分歧才设置 VERIFY_FAILED |
| 任意 / 请求 mining enable | 按完整门禁决定 | 请求本身不改变事故、phase 或 recovery epoch |

### 4.3 跨 UIP 伪代码

以下是目标逻辑，不是可执行代码；`persist` 包含持久化失败时保持关闭的语义。

```text
on_start():
    close_mining_and_normal_import_gates()
    load_network_identity_and_trusted_recovery_requirement()
    load_incident_journal_and_recovery_history()
    verify_history_order_and_rules_before_enabling_chain_progress()
    reconcile_partial_steps_with_databases()  # 不以 journal 单方面声称完成为准
    if required_history_unknown_or_missing: block(RECOVERY_HISTORY_MISSING)
    else: resume_saved_phase_and_recheck_all_gates()

on_btc_observation(observation):
    if accepted_history_may_have_changed(observation):
        close_mining_and_normal_import_gates()
        if phase == NORMAL: persist_local_diagnostic_and_phase(LOCAL_PAUSED)
        else: persist_observation_and_add_blocker_preserving_phase_and_journal()
        plan_read_only_when_pinned_evidence_is_available()
    elif trusted_local_dependency_is_temporarily_unavailable(observation):
        add_blocker(DEPENDENCY_WAIT)
    else:
        retry_dependency_wait_only()        # 不清除事故和其他 blockers

on_local_analysis_complete(result):
    if phase != LOCAL_PAUSED: return resume_saved_recovery_phase()
    if result.proves_btc_reorg_requires_shared_history_rewind:
        persist_incident_and_phase(HALTED)
    elif result.complete_and_consistent_and_no_network_rewind_needed:
        recheck_pinned_head_evidence_and_required_recovery_history()
        persist_local_resume_verified_and_epoch_baseline()
        clear_only_resolved_blockers_and_return_to_NORMAL()
    else:
        remain_LOCAL_PAUSED_for_retry_or_local_repair()

on_usdb_block(block):
    if intrinsically_malformed(block): return REJECT
    if required_recovery_history_is_not_verified(): return DEFER
    if known_removed_root_or_descendant_or_forbidden_selector(block): return REJECT
    if parent_or_branch_membership_unknown(block): return DEFER
    if not phase_allows_this_import(block): return DEFER
    result = verify_historical_selector(block, UIP_0006_0007_0008)
    if result.is_unresolved: return DEFER
    if result.is_proven_invalid: return REJECT
    if not verify_pow_and_execute_evm_and_system_rules(block): return REJECT
    return import_with_recovery_rules_checked_again_under_chain_lock(block)

on_rewind_artifact(artifact):
    if not schema_and_network_applicable(artifact): return REJECT_INPUT
    auth = verify_authority_against_recovery_history(artifact)
    if auth.is_unresolved: return DEFER_ARTIFACT  # 补历史，不凭未知 key 认定伪造
    if auth.is_invalid: return REJECT_INPUT
    if authenticated_conflict_with_history(artifact): add_blocker(ARTIFACT_CONFLICT); return
    if same_decision_already_recorded(artifact):
        return recheck_completion_or_resume_saved_step()  # 不倒退阶段
    if required_predecessor_missing(artifact): defer_artifact_and_fetch_history(); return
    if not evidence_plan_and_capabilities_match(artifact): return BLOCKED_PLAN
    close_mining_and_normal_import_gates()
    persist_prepared_plan_preserving_prior_incidents_and_journals(artifact)

mining_allowed():
    return required_recovery_history_verified_and_current_under_frozen_policy
       and blockers_are_empty and recovery_rules_loaded and local_dependencies_ready
       and ((phase == NORMAL and no_unresolved_incident)
            or (phase == PILOT and local_pilot_permission))
       and operator_wants_mining and chain_ready
       and current_pass_and_anchor_and_activation_are_eligible
```

`phase_allows_this_import`：NORMAL 走正常同步；LOCAL_PAUSED/HALTED/PREPARED/VERIFIED 不推进普通链头；
APPLYING/VERIFYING 只允许计划范围内受控重放；PILOT 允许目标的有效替代后代。
LOCAL_PAUSED 的本机重建使用独立、明确范围的维修计划，完成后重验，不复用全网回退授权。
PILOT 的矿工名单是运维启挖安排，不引入额外的出块白名单共识：验证者不能只因
某个合规 PoW 块来自未列入试运行名单的矿工就永久拒绝它。冲突检查与链导入必须串行化，
避免在恢复规则更新之后仍提交旧验证结果。

`DEFER_ARTIFACT` 本身不关闭健康节点；只有可信发现策略确认它属于本机必需恢复历史时，
才设置 RECOVERY_HISTORY_MISSING。不能通过发送任意高 epoch 文件强迫节点停机。

在恢复完成后才加入的节点不重新发起一次全网试运行：它补齐决定、验证有效前缀和
已经产生的替代分支，满足本机验证及既定完成条件后进入 NORMAL。恢复阶段可通过
复核已有证据快速推进，但不能跳过本机验证；Q8 验收基线已确认，具体完成记录编码
仍须在 UIP-0019 的契约冻结中落实。

普通 USDB PoW 分叉仍按既有合法分支选择规则处理。只有已授权恢复规则裁定的分支
退出候选集合，不能把任意 USDB fork 都升级成 BTC 恢复事件。

## 5. 恢复文件和历史：先冻结语义，再冻结字节格式

恢复文件至少绑定第 3.3 节的输入、动作/目标、失效分支规则、恢复前驱、证据摘要、
授权 policy/signer-set 版本与客户端能力。Q4 已确认 Ed25519/SHA-256 与 2-of-3 方向；
准确 schema、canonical encoding、domain 字节、整数和未知字段规则仍需冻结。
本文不提供伪装为最终格式的 JSON。根据已确认 Q2，共同链恢复文件处理 `rewind`；
`resume_verified` 是本机记录。Q4 已确认的
授权集合轮换属于独立控制记录，其处理不经过 EVM 回退状态机，详见首版方案。

建议签名覆盖一个确定性 decision body，排除 signature envelope 和自身 hash 字段；
`decision_hash` 标识恢复决定，不因同一 body 收集了另一组有效签名而变化。证据内容
需被摘要绑定，但下载镜像位置可独立分发。最终字段边界必须有跨语言字节级向量。
不同语义 body 同 epoch 才是决定冲突，不能因签名列表顺序不同制造冲突。

授权有效只说明该主体有权发布决定，不代替以下验证：

1. 网络/chain/genesis/registry 身份精确匹配，历史版本得到支持。
2. 顺序连续、previous decision hash 正确，signer-set 在该顺序上有效。
3. 对 rewind，BTC 证据支持选定历史，B/S 及保留前缀可以独立复验。
4. 被拒绝根、其他失效 BTC state identity 与实际影响一致，不能任意扩大撤销范围。
5. 本地可执行计划匹配当前数据库和完整恢复输入。

网络 epoch、决定 hash、本地 `upstream_reorg_epoch` 分别存储和展示。重复同一决定
复验结果后幂等返回；落后的节点补齐历史而非覆盖“最新文件”。旧决定永不因 EVM 回退
被删除；后续事故即使回退到更早安全块，仍须携带此前决定和显式 supersession 关系。
如果旧决定的正向目标已不可达，不能要求新节点先执行已失效的目标再应用后续决定：
应验证完整决定历史，按后续决定明确允许的重建路径执行；具体组合规则见 Q5。
若 BTC 后来重新采用曾被撤销的分支，也不能自动清空拒绝记录。Q5 基线要求旧 USDB
removed roots 继续排除；哪些 BTC state identity 可由后续决定重新允许新块引用，
仍需准确字段与组合验收，不能让本地缓存决定旧分支复活。

原设计的“同 epoch 不同 hash 拒绝”在这里限于**授权有效、网络适用**的决定。
恶意 peer 的伪造文件不能触发全局停机。签名重复/顺序不同、下载失败、过期镜像和
真正的授权 equivocation 也必须分别诊断。按 Q4 的授权轮换基线，仅涉及授权更新
的冲突先冻结相关控制操作；不能在链历史正常时把它当成 BTC 事故要求 EVM 回退。

**当前性的保证边界**：有效签名只能证明某份决定被授权，不能证明没有更晚决定。
Q5 已选择静态双源、持久缓存与入网核对，无周期性授权续签，并接受至少一个诚实、
及时、可达来源的假设。具体启动/缓存契约继续细化；该基线不承诺 fresh joiner 在
任意网络分区下都能自动得知最新规则。

恢复授权与 [#32](https://github.com/buckyos/usdb/issues/32) 的 checkpoint/price 授权目的不同。
#32 是治理讨论，不给本方案自动提供 signer 集合或门限；也不能据其早期背景描述推定
当前 UIP-0007 的 v1 已强制启用 checkpoint signer。恢复已确认使用独立 purpose/domain
和密钥；保管人和运营方身份后续落实。

## 6. 执行一致性与恢复门禁

建议将以下逻辑记录置于可在 geth 未启动时读取的位置；磁盘布局另行设计：

```text
incident: original observed heads, local epoch change, evidence references
plan: decision hash, datadir identity, old head, target, rules/history binding
journal: phase, blocker, step intent/result, archive manifest, verification result
completion: decision hash, verified target, pilot evidence, new local epoch baseline
```

进入 APPLYING 前要求归档清单完整并可读取、磁盘容量足够、进程/数据库排他权有效。
先持久安装分支拒绝规则并验证加载门禁，再允许改变 canonical state。任一崩溃点重启
先检查 journal、数据库实际结果与拒绝规则，不允许旧分支短暂启动后再检查。
SIGKILL 只能验证进程中断；真实断电/VM 掉电还须验证文件及目录 fsync 与存储顺序。

完成条件不是三个服务高度相同，而是：BTC-side 在选定 BTC 历史上收敛；USDB 到达
指定 S/H；每个保留 selector 有精确历史数据；EVM root、系统状态与独立重放相符。
重建可从更早 checkpoint 开始，但 checkpoint 必须绑定网络、状态和恢复历史，不能
继承已废弃分支。现有 `SetHead` 的自动回落结果不能直接当作成功。

试运行结束后持久 completion，再由 guard 复验同一决定及本机新 epoch 基线，最后
打开正常推进和启挖门禁。原事故保留审计记录，不以删除 `halted.json` 作为恢复协议。
完成记录与基线更新之间中断时，只能重复复验，不能自动把事故当成已解除。

回退包括账户余额、nonce、奖励、发行量、费用和 UIP-0011..0014 系统 storage。
交易重新执行、receipt 重新生成；原交易仅在签名/nonce/余额/依赖重新通过后尝试入池。
对 RPC、日志和索引消费者暴露恢复边界/removed 语义；不在本轮扩展到 BNS 业务恢复。

## 7. 跨 UIP 的所有权与下一步边界

| 规则 | 规范归属/本轮处理 |
| --- | --- |
| BTC-side state identity、精确历史查询、错误分类 | UIP-0006；复用现有定义，补充事故证据契约 |
| selector、父子 anchor、历史 block 验证 | UIP-0007；以后引用恢复 UIP，收敛 archive/rewind 二选一 |
| 历史 registry/version、网络激活 | UIP-0008/0009；补恢复规则的能力、授权根与激活绑定 |
| EVM/system state 与经济重放 | UIP-0010..0014；沿用目标高度规则，不为恢复另造经济公式 |
| miner anchor gap | UIP-0018；仍是本地策略，不成为回退界限或 finality 证明 |
| 安全目标、授权语义、恢复历史、废弃分支、fresh joiner | UIP-0019，Standards Track / Draft；公开讨论与准确编码待完成 |
| CLI、归档目录、journal、试运行协调、监控 | 实施/运维文档；实现必须满足协议与验收向量 |

Q1～Q8 的基线已确认，可据此细化只读 inspect/plan、证据与文件契约；准确格式和
授权根须在可写恢复与启用前冻结。Q7/Q8 须在上线前以实测参数和演练证据关闭。
本轮不把测试向量变成“已通过测试”，也不修改现有 UIP 的激活状态。

## 8. 待讨论问题与建议顺序

Q1～Q8 为 **Baseline Agreed**；项目组公开讨论、准确编码、角色落实和实测仍未完成。
设计基线确认不表示实施或上线已获批准。负责人列为职责建议，具体人选待项目安排。

| ID | 需要决定的问题 | 建议起点与取舍 | 冻结前阻挡什么 / 建议负责职责 |
| --- | --- | --- | --- |
| Q1 | 已被接受的 USDB 历史是否随 BTC canonical 历史撤销？ | 已确认：采用 D01/D03 的 deterministic rewind；归档仅审计。 | 规范修订 / 协议维护者 |
| Q2 | 哪些情况自动恢复？未影响引用的真实 reorg 和单机误报如何解除？ | 已确认：确证 BTC 重组使共享历史引用失效才需共同恢复；无影响事件、本机故障尽量自动恢复或单机维修。完整本地复验可解除 LOCAL_PAUSED，不制造全网 epoch。 | 实现本地与全网作用域 / 协议与节点工具维护者 |
| Q3 | 首版接受什么 BTC 分支与派生状态证据？ | 方向已确认：本地验证的 Bitcoin Core 历史 + 精确 state ref 重建 + 旧新分支材料；独立数据源作交叉检查，SPV 后置。证据 schema/范围及查询一致性继续细化。 | planner 可执行性 / BTC-side 与链验证维护者 |
| Q4 | 谁批准恢复，M/N、签名编码、密钥轮换/撤销怎样定义？ | 已确认：2-of-3 独立 Ed25519 签名，独立恢复权限域；授权集合轮换进入有序控制记录。保管人、公钥和准确编码后续落实。 | artifact parser/verifier、治理 / 协议治理与发布维护者 |
| Q5 | 如何发现必需恢复历史、拒绝陈旧视图，并组合第二次恢复？ | 已确认：GitHub + 独立静态镜像、有序记录及持久缓存，无周期性授权续签；接受至少一个诚实及时可达来源的当前性假设。完整 supersession 字段和组合验收仍须细化，旧 USDB 后缀不自动复活。 | 启动、fresh joiner、连续事故 / 协议与发布维护者 |
| Q6 | 首次激活、旧客户端、已经停链的网络如何处理？ | 已确认：持续运行启动前部署恢复能力；已有历史保留数据协调升级。恢复规则不随 EVM 回退撤销；已停链时不依赖不可到达的未来高度。实际网络采用记录和升级窗口后续落实。 | 网络激活与兼容承诺 / 链客户端与发布维护者 |
| Q7 | 恢复能力覆盖多深、保留多久、磁盘预算和 RTO/RPO 是什么？ | 已确认：两台官方矿工兼任完整恢复节点；288 热 undo、7 日/4 周备份、热 6h/总 24h/冷 48h 工程目标；有效前缀零丢失故障模型与协议撤销分开。实际范围和性能仍待测量。 | 归档/重建实现与上线容量 / BTC-side、客户端、运维维护者 |
| Q8 | 多少独立验证者、多少试运行块、多久观察，以及谁放行？ | 已确认：A/B + 按需 F；先单矿工 10 块/10 分钟，再双矿工；100 canonical 块 AND 连续 60 分钟 AND 两次 anchor 前进；当班负责人按门禁放行。非区块共识参数。 | PILOT 进入/退出与上线验收 / 测试与运维维护者 |

**以 UIP-0019 Draft 组织项目组公开讨论。** 尚需冻结的字段、连续事故
续接及配置边界见该 UIP 第 11 节；演练未完成前不能宣布已具备持续运行恢复能力。
