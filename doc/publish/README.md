# USDB 发布与上线文档

外部使用者和节点运维人员请从[用户与节点运维手册](../handbook/README.md)开始，按已发布版本完成安装、入网、维护和故障排查。本目录继续维护内部发布协调、网络初始化和验收记录。

## 1. 目录职责

本目录集中维护 USDB 跨工程的打包、发布、部署和上线编排。这里回答：

- 哪些源代码 revision 和协议参数组成一次 release；
- 需要构建、签名和发布哪些 artifact；
- 各组件按什么顺序 bootstrap、安装、启动和验收；
- public release 前有哪些阻断门禁、人工审批和回滚条件。

组件内部机制仍由各自文档维护。例如 snapshot 文件格式、签名算法和安装校验属于
`doc/balance-history`；本目录只规定它们如何进入 USDB release bundle 和上线流程。

## 2. 当前手册

- [USDB Release 总体流程](./usdb-release-process.md)
- [USDB 节点主机软件基线与准备工具](./usdb-node-host-prerequisites.md)
- [USDB testnet-v0 参数冻结清单](./usdb-testnet-v0-parameter-freeze.md)
- [GitHub CI 镜像与跨仓 Release 发布](./github-ci-image-and-release-publishing.md)
- [USDB Release 变更记录与 Changelog 管理](./usdb-release-change-management.md)
- [USDB 依赖安全策略](./usdb-dependency-security-policy.md)
- [USDB 依赖安全基线（2026-09-04）](./usdb-dependency-security-baseline-2026-09-04.md)
- [USDB 安全审计与 Go 工具链资格验证计划](./usdb-security-audit-and-toolchain-qualification-plan.md)
- [USDB Security Finding Registry](./security-findings/README.md)
- [CodeQL 初始基线（2026-09-04）](./security-findings/codeql-baseline-2026-09-04.md)
- [Bitcoin Core Release Image 与同步操作](./bitcoin-core-release-and-sync-operations.md)
- [USDB testnet-v0 首节点发布与部署操作](./usdb-testnet-v0-first-node-operations.md)
- [首节点异常退出后的区块持久性实验](./usdb-first-node-head-durability.md)
- [USDB Release Node Kit 与简化部署](./usdb-release-node-kit-and-deployment.md)
- [USDB Network 数据布局与 Release 兼容契约](./usdb-network-data-layout-and-release-compatibility.md)
- [USDB 测试网节点角色与 CPU 挖矿方案](./usdb-testnet-node-roles-and-cpu-mining.md)
- [USDB 节点矿工切换与运维](./usdb-node-mining-operations-design.md)
- [SourceDAO 受管操作与验证说明](./usdb-node-sourcedao-operations.md)
- [面向运维的手册覆盖复核（2026-09-14）](./usdb-operator-handbook-review-2026-09-14.md)
- [USDB 独立 DAO Bootstrap 参数、部署与验收核对](./usdb-independent-dao-bootstrap-review-2026-09-06.md)
- [USDB testnet-v0 深 BTC 重组停链与整网重置](./usdb-testnet-v0-deep-btc-reorg-operations.md)
- [USDB chain BTC 深重组恢复设计与实施计划](../usdb-btc-deep-reorg-recovery-design.md)：planned，统一恢复文件、客户端与矿工恢复、节点工具和独立 UIP 边界；尚不可用于线上回退。
- [UIP-0019：BTC 重组恢复](../UIP/UIP-0019-btc-reorg-recovery.md)：Standards Track / Draft，已收敛 Q1～Q8，尚待项目组公开讨论、实现验收与网络采用，未激活。
- [BTC 深重组恢复决策与统一状态机](../usdb-btc-recovery-review.md)、[测试向量](../usdb-btc-recovery-test-vectors.md)：M0 评审规格，待关键决策与验收参数冻结；向量尚未执行。
- [首版持续运行测试网恢复策略](../usdb-btc-recovery-testnet-policy.md)：Q4～Q6 授权、历史分发与客户端采用基线；未修改网络配置。
- [数据保留与恢复验收](../usdb-btc-recovery-retention-and-acceptance.md)：Q7～Q8 的副本、保留范围、恢复时间与试运行基线，官方矿工兼任恢复节点，尚未实测。
- [Balance-History 发布与 Snapshot 分发](./balance-history-release-and-snapshot-distribution.md)
- [Balance-history Snapshot 与 Indexer Checkpoint 兼容规则](./balance-history-indexer-checkpoint-compatibility.md)
- [USDB testnet-v1 网络包与首版发布准备](./usdb-testnet-v1-network-bundle.md)
- [USDB testnet-v0 Network Bundle](./usdb-testnet-v0-network-bundle.md)

## 3. 关联文档

- [Balance-History Snapshot 签名与信任说明](../balance-history/balance-history-snapshot-signing.md)
- [Balance-History 主网 Snapshot 操作指南](../balance-history/balance-history-mainnet-exact-height-snapshot-operations.md)
- [USDB Docker Deployment Plan](../usdb-docker-deployment-plan.md)
- [World-Sim Release Image Plan](../world-sim-release-image-plan.md)
- [UIP README](../UIP/README.md)

配套仓库还包括：

- `go-ethereum/docs/usdb`：USDB chain node、genesis、activation 和共识 E2E；
- `SourceDAO`：合约 artifact、bootstrap 参数和链上初始化验收。

这些文档仍是组件事实来源。后续可以逐步迁移发布编排内容，但不应把协议规范或组件实现文档
复制到本目录。

## 4. 文档状态约定

发布手册中的事项应标记为：

- `implemented`：代码和本地自动化已存在并验证；
- `manual`：已有确定流程，但仍需人工执行或审批；
- `planned`：设计方向明确，尚无可执行自动化；
- `blocked`：缺少冻结参数、外部依赖或安全决策，不能用于 public release。

开发期 smoke 成功不等同于 public release ready。手册必须分别记录本地验证、目标硬件验证、
跨进程 E2E、发布 artifact 验证和实际上线结果。
