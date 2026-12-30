# GitHub CI 镜像与跨仓 Release 发布

## 1. 目标与边界

本文定义 GitHub Actions、GHCR 和 USDB 跨仓 release manifest 的职责。发布流水线分为普通分支
校验和显式 release tag 构建两层：

- `pull_request` / `master` push 只运行 Fast CI，用于合并前后反馈；
- Go coordinator 按固定 revision lock 运行 Nightly / Weekly 跨仓长测，并保留日志与报告；
- 两仓同名、不可移动的 annotated release tag 重新运行 Fast gate，并发布 `linux/amd64` 候选镜像；
- 每个镜像绑定 source commit、OCI digest 和 GitHub provenance attestation；
- manifest workflow 只接收 release ID，从两仓同名 tag、compatibility lock、tag build 和 network bundle
  派生 revisions、四个镜像 digest 与 genesis identity；
- candidate manifest 从 bundle 派生并冻结 release-approved snapshot record、可信公钥目录及公开下载身份；
- candidate 与 publish workflow 都必须确认 record 和全部对象已在公开 HTTPS 端点完整可用，节点是否采用该
  snapshot 仍由 `usdb-node setup` 显式选择。

Snapshot 大文件由独立对象存储分发，不进入 GitHub Release；最终 GitHub Release 和节点部署批准仍由
受保护的 publish workflow 负责。
SourceDAO 提供独立的一次性 bootstrap 工具镜像。锁定 revision 的 main push Fast workflow
在合约检查后调用 `usdb-tools-image.yml`，发布镜像、SBOM、provenance 和漏洞扫描证据；
candidate 必须找到包含该构建的成功 run。目标节点通过
[usdb-node sourcedao](usdb-node-sourcedao-operations.md) 执行，其他主服务不受其生命周期管理。

GitHub 官方参考：

- [Publishing Docker images](https://docs.github.com/en/actions/tutorials/publish-packages/publish-docker-images)
- [Artifact attestations](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations)
- [GitHub Container Registry permissions](https://docs.github.com/en/packages/learn-github-packages/about-permissions-for-github-packages)
- [Deployment environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)

## 2. 三层身份

不要用同一个 version 字符串表达所有层级：

| 层级 | 示例 | 用途 |
| --- | --- | --- |
| 源码候选 | Git commit `0123...` | 三仓独立开发和普通 CI 身份 |
| 发布选择器 | 两仓同名 tag `usdb-testnet-v0-r1` | 冻结本次 USDB / Go commit 组合 |
| OCI artifact | `ghcr.io/buckyos/usdb-chain@sha256:...` | 节点实际拉取和执行的不可变字节 |
| 部署 release | `usdb-testnet-v0-r1` | 一次跨仓、跨 artifact 的部署集合 |
| 网络 bundle | `usdb-testnet-v0` | chain ID、genesis、BTC source 和公共网络身份 |
| CI 资格 | `fast` / `nightly` / `weekly` | 该 release 精确 revision 组合已完成的最高门禁及 run 证据 |

`deployment release` 更新不一定重置网络。仅替换经过兼容性验证的 binary/image 时可发布 `r2` 并
滚动重启；改变 genesis、链身份或 block-0 activation 时必须生成新 network bundle 和空数据目录。

## 3. Release Tag 与候选镜像流水线

### 3.1 Release tag 规则

节点的 `release_id` 同时作为 `buckyos/usdb` 和 `buckyos/go-ethereum` 的 annotated Git tag。v1 命名规则为：

```text
usdb-testnet-v<network-version>-r<release-sequence>
usdb-mainnet-v<network-version>-r<release-sequence>
```

例如 `usdb-testnet-v0-r1`。这里的 `vN` 是 network generation，不是 UIP 或软件大版本；`rN` 是同一
network generation 上不可移动的 deployment release sequence。兼容 binary/image、运维配置、部署
artifact 或支持未来 activation 的代码发生变化时递增 `rN`。genesis、chain ID 或其他 block-0
identity 变化时必须创建新的 network generation，例如从 `usdb-testnet-v0-r3` 转为
`usdb-testnet-v1-r1`，不能继续沿用 `v0`。在线协议升级仍由 activation matrix 的 policy version 表达。

release tag 必须满足：

- 两仓 tag 名完全相同，但分别指向各自被选择的 commit；
- tag target 必须属于仓库 `master` 历史；
- tag 必须是 annotated tag，不能使用 lightweight tag；
- GitHub tag ruleset 必须禁止更新和删除 `usdb-testnet-*` / `usdb-mainnet-*`；
- tag build 因 runner、网络等临时故障失败时，重跑同一个 workflow run；
- 需要修改源码、compatibility lock 或构建输入时，保留旧 tag 并创建下一个 `rN`，不能移动 tag。

两仓 tag push 不是原子操作。只推送成功一个 tag 时允许对应仓库完成独立 release build，但 manifest
必须等两个同名 tag 和两个成功 tag build 都存在后才能生成。SourceDAO 不创建同名 tag，其 revision
由 Go tag commit 内的 compatibility lock 唯一确定。

推荐冻结顺序：

1. push 目标 USDB commit `U` 和 SourceDAO commit `S`，等待两个仓库的普通 Fast CI 通过；
2. 使用协调工具把已发布的 `U`、`S` 原子写入 Go `scripts/usdb/ci-revisions.json`；
3. push 目标 Go commit，记录明确的 40 字符 commit `G`，等待普通 Fast / cross-repository golden 通过；
4. 人工确定尚未使用的 `release_id`；
5. 分别在 `U`、`G` 上创建同名 annotated tag，不能隐式使用可能继续变化的本地 `HEAD`；
6. push 两个 tag，等待两仓 `USDB Release Build` 成功；
7. 选择 `fast`、`nightly` 或 `weekly` 资格；后两者先在 Go 同名 tag 上手工运行对应长测；
8. 从同名 release tag 手工运行 manifest workflow，选择已完成的资格级别；release ID 自动取自该 tag。

协调工具位于 Go 仓库 `scripts/usdb/prepare_release.py`。默认从脚本所在 `go-ethereum` checkout
推导其上级 workspace，因此标准 sibling 布局不需要传 `--workspace-root`；非标准布局可显式覆盖。
推荐命令：

```bash
cd /path/to/go-ethereum

# 检查三仓提交与变更条目。示例仅在 r28 已发布后使用，按实际上一版替换。
python3 ../usdb/docker/scripts/tools/release_notes.py audit-fragments \
  --repository-root ../usdb --since-release usdb-testnet-v1-r28

# 预检，不修改 lock。
python3 scripts/usdb/prepare_release.py sync-lock

# USDB 与 SourceDAO Fast CI 都通过后更新两个 dependency lock，提交并 push Go master。
python3 scripts/usdb/prepare_release.py sync-lock --commit --push

# Go Fast CI 通过后预检 tag，再显式创建和 push。
python3 scripts/usdb/prepare_release.py tag --release-id usdb-testnet-v0-r1
python3 scripts/usdb/prepare_release.py tag \
  --release-id usdb-testnet-v0-r1 --create --push
```

`sync-lock` 同时更新 USDB 与 SourceDAO revision，不需要手工编辑 lock。工具只接受 clean、已发布且
等于对应远端主分支的 HEAD；`--push` 续推期间任一 dependency HEAD 再次前进都会失败关闭。两个远端
之间无法原子 push；如果 USDB tag
已成功而 Go tag push 失败，必须修复问题后继续 push 已创建的同一 Go tag，不能删除、移动或重建
已经发布的 release tag。`--no-fetch` 仅供明确需要使用现有 remote-tracking refs 的离线检查。

独立浏览器与公共 RPC 已迁到 [USDB Explorer](https://github.com/buckyos/usdb-explorer)，
在该仓库使用 `python3 scripts/prepare_release.py --version X.Y.Z` 准备 `vX.Y.Z` tag，
独立运行 `ci.yml` → `release-build.yml` → `release-publish.yml`。节点的跨仓 tag 和
compatibility lock 不参与 Explorer 发版。

本仓库的旧 Public build/Publish workflow 已退役，后续只在 Explorer 仓库发布。
`usdb-public-v0.1.0` 的 tag、未发布草稿及附件仅作为历史记录保留，不安排发布或迁移资产。
草稿附件仍不能匿名下载；部署应使用 Explorer 后续发布的安装包。
网络资料由 [Explorer 契约导出工具](../interfaces/explorer-rpc-v1.md)提供。

#### 补跑遗漏的标签构建

两仓从包含 `workflow_dispatch` 的版本开始支持。先确认两个远端标签都存在、Actions 已启用，再查看各自的运行记录。

```bash
REL=usdb-testnet-v1-r29
for repo in usdb go-ethereum; do
  gh run list -R "buckyos/$repo" -w usdb-release-build.yml -b "$REL"
done
```

- 已成功的仓库无需操作。排队中或运行中请等待。
- 已有失败记录，优先用 `gh run rerun RUN_ID -R buckyos/仓库名` 重跑全部任务，确保所有镜像属于同一 attempt。
- 标签已推送但未创建运行时，在缺失的一仓执行下面的命令。网页端在 **Use workflow from** 选择同一标签。

```bash
# 例如只有 Go 仓库缺少构建
gh workflow run usdb-release-build.yml -R buckyos/go-ethereum --ref "$REL"
# 仅当 USDB 仓库也缺少构建时才执行
gh workflow run usdb-release-build.yml -R buckyos/usdb --ref "$REL"
```

补跑仍需验证附注标签、主线归属、Fast 和镜像构建。自动和手动构建按标签串行，已有成功记录会拒绝重复构建。
旧标签若不包含手动入口，且没有可重跑的记录，保留原标签并使用下一个发布序号。不要删除或移动原标签。

### 3.2 USDB services

入口：

- [USDB Fast](../../.github/workflows/usdb-fast.yml)
- [USDB Release Build](../../.github/workflows/usdb-release-build.yml)
- [USDB Services Image](../../.github/workflows/usdb-services-image.yml)
- [services Dockerfile](../../docker/Dockerfile.usdb-services)

`master` push 的 Rust Fast CI 只执行代码校验。`USDB Release Build` 收到合法 release tag 后重新执行
同一 Fast gate，再调用 image workflow。image workflow 也支持人工诊断，但只有 release-tag build
产生的 run 才能进入跨仓 manifest。选中的 commit 必须属于 `master` 历史。发布名格式为：

```text
ghcr.io/buckyos/usdb-services:git-<40-char-sha>-run-<run-id>-<attempt>
```

### 3.3 USDB chain

入口位于 `go-ethereum`：

```text
.github/workflows/usdb-fast.yml
.github/workflows/usdb-release-build.yml
.github/workflows/usdb-chain-image.yml
Dockerfile
```

普通 `master` Fast 不发布 release image。Go `USDB Release Build` 必须在 release tag 上重新通过 Go Fast
和 cross-repository golden jobs，才调用 chain image workflow：

```text
ghcr.io/buckyos/usdb-chain:git-<40-char-sha>-run-<run-id>-<attempt>
```

### 3.4 Bitcoin Core

入口：

- [Bitcoin image workflow](../../.github/workflows/usdb-bitcoin-image.yml)
- [Bitcoin release Dockerfile](../../docker/Dockerfile.bitcoin-core)
- [Bitcoin image 与同步手册](./bitcoin-core-release-and-sync-operations.md)

该 workflow 由 USDB release-tag build 调用，从同一 `usdb` commit 构建经过上游签名校验的
Bitcoin Core 28.1 image：

```text
ghcr.io/buckyos/usdb-bitcoin-core:bitcoin-28.1-git-<40-char-sha>-run-<run-id>-<attempt>
```

### 3.5 OCI candidate tag 与 digest

不要混淆 Git release tag 和 OCI candidate tag。Git release tag 冻结源码组合；OCI candidate tag
只用于定位每次 workflow run/attempt 的镜像，避免静默覆盖前一次候选。节点和 release manifest
一律使用 digest：

```text
ghcr.io/buckyos/usdb-services@sha256:<64-char-digest>
ghcr.io/buckyos/usdb-chain@sha256:<64-char-digest>
ghcr.io/buckyos/usdb-bitcoin-core@sha256:<64-char-digest>
```

三个 workflow 都写入 OCI source/revision/version labels，生成 BuildKit provenance/SBOM，并通过
`actions/attest` 生成 GitHub attestation。跨仓 coordinator 会同时校验：

- digest 在 GHCR 中存在；
- attestation 来自规定的 signer workflow；
- attestation source digest 等于 manifest 中冻结的 Git commit；
- runner 不是 self-hosted runner。

### 3.6 最终 image digest 漏洞扫描

三类 image workflow 在 publish 和 attestation 之后调用同一套 digest scan。扫描输入只能是
`ghcr.io/buckyos/<image>@sha256:<digest>`，不能使用 candidate tag；scanner、数据库下载、JSON/SARIF
格式校验或 artifact 上传失败都会使 image-producing workflow 失败。每次扫描保存：

- 包含全部 severity 的 Trivy JSON；
- 只包含 High/Critical 的 SARIF；
- 绑定 image digest、source revision、policy、severity counts 和 report SHA-256 的 metadata；
- 覆盖上述文件的 `SHA256SUMS`。

证据 artifact 名称包含 image 类型、workflow run ID 和 attempt，保留 30 天。正式 release tag 的
策略如下：

| Image | `testnet` tag | `mainnet` tag | 说明 |
| --- | --- | --- | --- |
| `usdb-services` | report-only | High/Critical 阻断 | 测试阶段按需进行批次复审，正式主网严格处理 |
| `usdb-bitcoin-core` | report-only | High/Critical 阻断 | 测试阶段保留完整报告，正式主网严格处理 |
| `usdb-chain` | report-only | High/Critical 阻断 | 测试网保留 ETHW 继承基线及后续变化报告 |

测试网 tag 和普通分支的 image dispatch 均为 report-only；选择 mainnet tag 时仍严格执行。
report-only 只放宽未处置 finding 的阻断，不放宽 scanner 和证据有效性。Fast、cross-repository
golden、CodeQL 和共识差分测试继续运行，不以审查指纹变化要求每个测试版都先完成人工复审。
Fast 仅在 mainnet release 保留编译前的严格 `check-scope`；本地 Fast 不检查当前源码的审查资格。

Release Candidate resolver 只选择同一 release tag/source revision 上成功的 image-producing run，
测试网可以携带未处置告警及失效审查记录继续资格验证；扫描器或证据错误仍阻止 candidate 选取。
该阶段先把报告绑定到 producer run，后续 schema 升级再把 scan metadata digest 写入 release manifest。

2026-09-07 起，严格门禁按未处置 High/Critical 执行。完整 JSON/SARIF 不过滤；
`metadata.json` 升级为 `usdb-image-vulnerability-report:v2`，继续保留原始数量，另行记录
例外目录哈希、接受数量、未处置数量、最终结论及 `policy-decision.json` 哈希。
证据包同时包含 `exceptions.json`（有登记时）和逐条 `policy-decision.json`，均纳入 `SHA256SUMS`。

`.github/security/image-vulnerability-exceptions.json` 中的本批例外仅适用于正式 testnet tag，
2026-10-07 UTC 起失效，不覆盖 mainnet 或 Rust/其他语言依赖。匹配条件包括精确 CVE、
包名、安装版本、severity、Debian 版本、架构及已审查源码/构建/部署文件指纹；出现
`FixedVersion` 时也不再接受原例外。源码增删改会将相关项记录为未处置，不自动更新指纹或延长例外。
未分类、过期或失效项仅在 strict 模式阻断；目录损坏、扫描输入身份不一致始终失败。
services 报告还必须包含 4 个 USDB Rust 二进制和 Ord 的 `rustbinary` 依赖清单，
避免缺少静态依赖元数据时被误判为零漏洞。详见
[`release-image-2026-09-07.md`](security-findings/release-image-2026-09-07.md)。

#### 按需进行批次安全复审

在 Actions 手工运行 `Release Security Review`（`release-security-review.yml`）：

1. 选择包含该 workflow 的目标 release tag，并填写该 tag 构建的 services 和 Bitcoin 两个完整
   `ghcr.io/buckyos/...@sha256:...` 引用；它们可从镜像构建 summary 或 release manifest 取得。
2. 默认 `report-only`，并行收集源码审查范围检查及两个镜像的新 Trivy JSON/SARIF、逐条分类和
   digest-bound metadata。源码指纹失效不会阻止镜像扫描收集证据。
3. 人工对照上次 review 的源码差分、新增/修复漏洞、可达性和部署缓解条件，决定修复或更新例外。
   workflow 只收集和校验证据，不代替人工安全审核，也不修改指纹、例外内容或有效期。
4. 稳定候选需要严格核验时，选择 `strict`；失效源码范围或未处置 High/Critical 会使此次独立
   审核失败，不影响已经完成的测试版构建。更新 review 后，以新 tag 及其对应镜像再次验证。

该入口不编译、不重新发布镜像，也不触发 release 发布。两个镜像必须对应所选 ref 的同一源码
revision；引用错误或缺失 Rust binary 依赖覆盖仍报错。也可以选择普通分支收集诊断，但现有
testnet 专用例外不会在分支上生效。`report-only` 成功表示证据收集完成，不表示安全审核通过。

普通 Fast 中的历史扫描 fixture 测试只验证固定报告在审查当日的分类逻辑，并覆盖指纹失配拒绝；
不会将历史镜像报告当成当前工作树已经通过安全复审的证据。

### 3.7 CI 资格与可安装候选

资格等级与发布介质是两个维度。三个等级都生成相同的完整 GitHub Release assets，因此都可通过
release-bound installer 部署：

| 等级 | 必需证据 | 适用场景 |
| --- | --- | --- |
| `fast` | 两仓 release-tag Fast/build、locked SourceDAO Fast | 高频测试网构建、快速回归 |
| `nightly` | `fast` 加同一 Go revision/lock 的 Nightly 全矩阵 | 较稳定的集群测试候选 |
| `weekly` | `fast` 加同一 Go revision/lock 的 Weekly 全矩阵；Weekly 同时执行 Nightly 分片 | 发布前完整候选 |

中央长测位于 Go 仓库：

```text
.github/workflows/usdb-nightly.yml
.github/workflows/usdb-weekly.yml
.github/workflows/usdb-integration.yml
```

定时任务验证默认分支当时的精确 Go SHA；需要为某个 release tag 取得确定资格时，在 Go 仓库对同名
tag 手工 dispatch：

```bash
gh workflow run usdb-nightly.yml \
  --repo buckyos/go-ethereum \
  --ref usdb-testnet-v0-r1
```

`rN` 只表示不可移动的 deployment release sequence，不隐含测试等级。资格写入 manifest 后属于发布
身份的一部分：已经发布的 `fast` release 不能修改为 `nightly`；同一组源码后续通过更高等级时，创建
新的 `rN`，可以让新 tag 指向相同 commit，但仍须重新执行 tag build、candidate 和 publish 门禁。

Git tag 和 `release_id` 始终保持原格式；GitHub Release title 是紧凑展示名，按资格、网络代次和
release sequence 排列。正文、tag 和 manifest 保留完整身份：

```text
[FAST] testnet-v0-r8
[NIGHTLY] testnet-v0-r9
[WEEKLY] testnet-v0-r10
```

`Pre-release` 仍只表达 testnet 发布属性，不能复用为 Fast/Nightly/Weekly 标志。publish resolver 会从
manifest qualification 派生 canonical title，并拒绝 title 与资格不一致的已有 Release。

### 3.8 构建缓存与镜像层复用

USDB services 与 Bitcoin Core 的 BuildKit GHA 缓存分别使用
`usdb-services-linux-amd64` 和 `usdb-bitcoin-core-linux-amd64` scope，避免两个构建覆盖同一个默认缓存。
缓存仅用于加速构建；每个 release 仍从锁定的 commit 构建候选，继续生成当前 revision 的 provenance、
SBOM 和扫描证据，不直接把旧 release 的镜像 digest 当作新候选。

GHA 缓存仍受 GitHub ref 的访问边界约束，独立 scope 不代表不同 release tag 一定能读取彼此的缓存，
也不能保证两个版本产生相同的镜像层。当前不增加跨 tag 的 registry cache、历史镜像选择器或证明转移机制；
后续如需扩大复用范围，应单独验证缓存来源、依赖更新和 release 身份绑定。
参见 [Docker GHA cache scope 与访问限制](https://docs.docker.com/build/cache/backends/gha/#scope)。

## 4. 一次性 GitHub 配置

在第一次发布前完成：

1. 允许仓库 workflow 使用 `packages: write`、`attestations: write` 和 `id-token: write`。当前 OCI
   candidate 不创建可选的 GitHub artifact storage record，因此不需要 `artifact-metadata: write`；
   provenance 仍同时写入 GitHub attestation 和 OCI registry。
2. 首次创建 `usdb-services`、`usdb-chain`、`usdb-bitcoin-core` package 后，将其设为 public，便于节点匿名拉取；如果保持
   private，则必须给 `buckyos/usdb` coordinator 仓库授予三个 package 的 Actions read access。
3. 创建 `testnet-release-candidate` Environment，配置 required reviewer、禁止发起人自审，并把允许部署的
   tag 限制为 `usdb-testnet-*`。
4. 创建 `usdb-release` Environment，配置独立 required reviewer、禁止发起人自审、禁止管理员绕过，并只
   允许 `usdb-testnet-*` / `usdb-mainnet-*` tag。
5. Environment 名称被 workflow 引用时 GitHub 可以自动创建无保护 environment，因此首次运行前必须在
   repository settings 中人工确认上述 protection rules 已真实生效。
6. 为 `master/main` 保持 branch protection，确保 release tag 只能指向已进入主线的 commit。
7. 为 `usdb-testnet-*` / `usdb-mainnet-*` 配置 tag ruleset，限制创建者并禁止 update/delete。
8. 不把 snapshot signing key、SourceDAO bootstrap private key 或 BTC RPC secret 放入这些 workflow。

GitHub-hosted runner 是当前 provenance 信任边界。后续若使用 self-hosted release runner，必须重新定义
runner hardening 和 attestation policy；当前 coordinator 会明确拒绝 self-hosted provenance。

## 5. 跨仓 Candidate Manifest

入口：

- [candidate workflow](../../.github/workflows/usdb-release-candidate.yml)
- [manifest tool](../../docker/scripts/tools/release_manifest.py)
- [manifest tests](../../docker/scripts/tools/test_release_manifest.py)

完成第 3 节的 tag build 后，从同一个 release tag 手工运行 `USDB Release Candidate Manifest`。
workflow 不再接受 `release_id` input，而是直接把所选 tag 的 `github.ref_name` 作为 release ID：

在 GitHub Actions 页面点击 `Run workflow` 时，必须先在 `Use workflow from` 下拉框选择同名
release tag，不要保留默认的 `master`；同时选择该 revision 已实际完成的 `qualification_level`：

```bash
gh workflow run usdb-release-candidate.yml \
  --repo buckyos/usdb \
  --ref usdb-testnet-v0-r1 \
  -f qualification_level=fast
```

workflow 会：

1. 解析两仓同名 annotated tag 并取得 USDB / Go revision；
2. 检查两个 tag target 都属于各自 `master` 历史；
3. 从 Go tag commit 的 compatibility lock 取得 SourceDAO revision，并要求其中 USDB revision 等于
   USDB tag target；
4. 每仓只接受该标签唯一成功的 `USDB Release Build`，允许 `push` 或 `workflow_dispatch`，
   核对运行名称、标签、提交及所需子工作流的完整标签引用和 SHA。锁定的 SourceDAO Fast 仍只接受 `push`；
5. `nightly/weekly` 额外要求同一 Go revision 上成功的中央长测 run，不允许借用其他 commit 的结果；
6. 从 run ID、attempt 和 source commit 构造唯一 candidate tag，再把 tag 解析为不可变 OCI digest；
7. 严格校验 `testnet-v0` network bundle，并用选中的 Go revision 重算 genesis block hash；
8. 验证三个 OCI artifact 的 digest、signer workflow 和 source commit；
9. 使用 USDB annotated tag 的固定 tagger timestamp 生成确定性 manifest；
10. 找到同一 network bundle 最近一个已发布 release，校验其 manifest，并从三仓冻结 revision range
    生成结构化 changelog、compatibility 摘要和完整 commit inventory；
11. 再次读取验证 `usdb-release-manifest.json` 与 `release-changes.json`，上传 JSON、checksum 和 Markdown，
    保留 30 天供 review；
12. 拒绝已经存在未过期同名 candidate artifact 的第二次独立 dispatch，避免 publish 阶段自动选择“最新”。

不存在 tag、tag 不是 annotated tag、tag target 不在主线、成功 release build 缺失或存在歧义、
compatibility lock 不匹配、genesis hash 漂移或 attestation 不匹配时都会 fail closed。自动解析只用于
消除人工复制错误；最终 manifest 仍记录完整 revisions 和 digest-only image reference。

本地创建同一 schema 的示例：

```bash
python3 docker/scripts/tools/release_manifest.py create \
  --bundle-dir docker/networks/testnet-v0 \
  --output /tmp/usdb-release-manifest.json \
  --release-id usdb-testnet-v0-r1 \
  --created-at-utc <USDB_ANNOTATED_TAG_UTC_TIMESTAMP> \
  --compatibility-lock /path/to/go-ethereum/scripts/usdb/ci-revisions.json \
  --usdb-revision <40-char-sha> \
  --go-ethereum-revision <40-char-sha> \
  --source-dao-revision <40-char-sha> \
  --services-image ghcr.io/buckyos/usdb-services@sha256:<digest> \
  --chain-image ghcr.io/buckyos/usdb-chain@sha256:<digest> \
  --bitcoin-image ghcr.io/buckyos/usdb-bitcoin-core@sha256:<digest> \
  --sourcedao-tools-image ghcr.io/buckyos/sourcedao-bootstrap-tools@sha256:<digest> \
  --qualification-level fast \
  --qualification-evidence /path/to/qualification-evidence.json
```

`qualification-evidence.json` 使用 `{"evidence":[...]}` 结构，每条记录冻结 suite、repository、workflow、
revision、run ID 和 attempt。工具会要求证据集合与所选等级精确相等并与三仓 revision 一致。

当前 v6 candidate manifest 固定以下边界：

- 只接受 canonical `buckyos` repositories 和 GHCR image names；
- 只接受完整 lowercase Git SHA 和 digest-only image reference；
- 固定平台为 `linux/amd64`；
- 绑定 `network.json`、genesis、BTC origin/registry 和 snapshot trusted-key catalog hash；
- 绑定 Go commit 内的 compatibility lock hash，并拒绝混搭其他 `usdb/SourceDAO` revision；
- 绑定 `fast/nightly/weekly` 资格及对应的不可变 Actions run 证据；
- 绑定 data layout、各服务 storage/source identity 和 runtime compatibility ID；
- 可选 snapshot record、record SHA-256/URL、height、BTC block hash、snapshot ID、下载规模、signer 和
  trusted-key catalog 必须与 tagged bundle 完全一致，且 height 不得超过 BTC index origin；
- candidate 和 publish 都会精确比对公开 content-addressed record，对四个对象执行 HTTPS/Content-Length
  availability 检查，并对 DB 执行 1-byte Range 探测。record 由 uploader 最后发布，因此未完成的大文件
  上传不能进入 candidate；远端整文件 SHA-256 不在 CI 中重复下载计算，节点安装时仍会逐文件完整校验。

## 6. 从 Candidate 到正式 Release

入口：

- [publish workflow](../../.github/workflows/usdb-release-publish.yml)
- [publish resolver](../../docker/scripts/tools/release_publish_resolver.py)
- [publish resolver tests](../../docker/scripts/tools/test_release_publish_resolver.py)

Actions artifact 会过期，因此不能作为节点长期信任入口。candidate review 完成后，从同一 release tag
手工启动 publish workflow：

在网页操作时同样只需要把 `Use workflow from` 设为该 release tag，不再填写重复的 release ID。
publish 直接从 tag 推导 ID；preflight 会重新校验唯一 candidate artifact、tag target 和 release identity，之后才进入
`usdb-release` Environment 审批；审批通过才会创建或验证 GitHub Release。

```bash
gh workflow run usdb-release-publish.yml \
  --repo buckyos/usdb \
  --ref usdb-testnet-v0-r1
```

preflight job 自动定位唯一成功且未过期的 candidate run/artifact，只拥有 read permission。`publish` job
引用固定 `usdb-release` Environment；通过 required reviewer 审批后才取得 `contents:write`，然后：

1. 再次验证两仓 annotated tag target 和主线 ancestry；
2. 下载原 candidate archive，并校验 GitHub Actions artifact digest、archive 文件集合和 manifest checksum；
3. 使用 tagged USDB/Go source 重新校验 v2 compatibility lock、manifest、release changes 和 network bundle；
4. 再次验证三张 digest-pinned OCI image 的 signer workflow、source revision 和 provenance；
5. 从 tagged source 生成稳定的 public network bundle、self-contained node kit 及 SHA-256；
6. GitHub Release title 使用 `[FAST|NIGHTLY|WEEKLY] <testnet|mainnet>-vN-rN`，tag 仍使用完整
   `release_id`；testnet 创建 prerelease，mainnet 创建普通 release，且两者都不更新 mutable `latest`；
7. release 已存在时只允许 title、notes、flags、完整 asset 集合和每个 SHA-256 全部一致，否则 fail closed。

当前 Release assets 固定为：

- `usdb-release-manifest.json`；
- `usdb-release-manifest.json.sha256`；
- `release-changes.json`；
- `release-changes.json.sha256`；
- `release-changes.md`；
- `<release_id>-network-bundle.tar.gz`；
- `<release_id>-network-bundle.tar.gz.sha256`；
- `<release_id>-node-kit.tar.gz`；
- `<release_id>-node-kit.tar.gz.sha256`；
- `install-<release_id>.sh`；
- `install-<release_id>.sh.sha256`；
- `install-usdb-node.sh`；
- `install-usdb-node.sh.sha256`。

node kit 内含 release manifest、network bundle、批准的 snapshot record、部署 Compose 和 `usdb-node`
控制器。它将 image digest、snapshot 来源和服务顺序从人工输入改为 release-owned 输入，但仍不包含
secret、snapshot DB 或节点数据。安装和运行
流程见 [Release Node Kit 与简化部署](./usdb-release-node-kit-and-deployment.md)。
结构化变更的 schema、compatibility 推导和 review 规则见
[Release 变更记录与 Changelog 管理](./usdb-release-change-management.md)。

正式节点只按 release ID、manifest hash 和 digest 安装，不能自动追踪 `latest`。Fast-qualified testnet
prerelease 同样包含全部安装资产，是否允许进入某个集群由该集群自己的最低 qualification policy 决定。
private key、RPC credential、
节点本地 `node.env` 和实际 snapshot 大文件不得进入 GitHub Release。v4 manifest 已冻结 snapshot release
record、URL、大小、SHA-256、signer 和 catalog hash；v6 进一步冻结 CI qualification。节点仍可在
`setup` 中选择 full sync。PoW 校准、
E2E 与人工批准证据继续保留在对应 workflow/deployment record。

## 7. 当前限制

- 当前 Dockerfile 的所有 base image 尚未固定 digest；候选 artifact 可审计，但未达到完全可重复构建。
- services image 仍包含当前 testnet 不使用的 ord binary 和 Web assets，后续可按发布频率拆分。
- 当前 workflow 只发布 `linux/amd64`，增加架构必须分别完成容量和共识一致性测试。
- publish workflow 当前只接受已冻结的 `usdb-testnet-v0` bundle；未来 mainnet bundle 冻结后需显式加入映射。
- GitHub Environment protection rules、tag ruleset 和 release immutability 是 repository settings，不能只靠
  workflow 文件声明，首次发布前必须人工复核。
- publish workflow 不更新节点 `node.env`，也不上传实际 snapshot 大文件。
- `scripts/usdb/ci-revisions.json` 仍是联合 CI baseline，不是 release manifest。
