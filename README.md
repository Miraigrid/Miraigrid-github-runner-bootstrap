# Miraigrid GitHub Runner Bootstrap

为 Miraigrid 前端、后端和 Tax 提供持久化 Docker Runner。下载缓存复用，临时目录及时清理，缓存超过预算时淘汰。每个 Runner 使用独立状态和依赖缓存；完整 VM 默认使用独立 BuildKit，LXC 可以显式选择宿主 Docker。

## 存储策略

| 内容 | 默认策略 |
| --- | --- |
| Runner / BuildKit 控制台日志 | Docker `logging: none`，不写本地容器日志 |
| GitHub 作业日志和测试结果 | 正常上传 GitHub |
| Runner `_diag` | 每文件 1 MiB、保留 1 天；维护时关闭的日志合计最多 32 MiB，跳过打开的文件 |
| npm / pnpm / Composer / Go / 工具下载缓存 | 独立挂载；总磁盘小于 32 GiB 时预算 3 GiB，其他为 6 GiB |
| 浏览器 | 链接到镜像内预装版本；额外下载的旧版本在闲置超过 7 天且空间不足时清理 |
| 工作区 | 作业结束清理三个仓库已知产物，始终保护 Git 跟踪文件；Git 查询降权到 runner uid/gid 1001 |
| 临时文件 | `TMPDIR` 指向 Runner 自身 `_work/_temp`，由 Runner 在任务开始和结束时清理；不计入依赖缓存预算 |
| Docker 构建缓存 | 私有 BuildKit，GC 目标 2 GB，最低空闲目标 5 GB |
| 有归属标签的 CI Docker 资源 | 只清理本 Runner 资源，保留被使用的镜像及最近 2 个闲置镜像 |
| 新任务保护 | 清理后不足 5 GiB 或不足磁盘 20% 空闲时，开始钩子失败，阻止继续执行任务步骤 |

这些是维护回收目标，不是文件系统硬配额。运行中的任务、下载、镜像、BuildKit GC 以及近期浏览器版本可能暂时超过预算。每分钟的维护在没有 `Runner.Worker` 时运行；开始钩子与维护使用同一把锁。取消作业后，空闲维护仍可回收本 Runner 的孤儿资源。

空间充足且未超预算时不删除缓存。超预算后按使用情况淘汰整个缓存类别，避免随机删除文件破坏 pnpm / Go 索引；下次需要时重新下载。`node_modules` / `vendor` 会删除，包下载缓存保留。

依赖预算只统计下载缓存桶和浏览器，不包含 `/cache/tmp`、Docker 客户端配置或作业临时目录。完成钩子不因作业尚未释放的临时空间而额外淘汰缓存；下一任务开始前，Runner 自带的临时清理会先运行，随后开始钩子再检查真实空闲空间。旧版 `/cache/tmp` 只在无作业时清理，不删除当前 Worker 可能使用的临时文件。

工作区包括前端 `out/`、后端 `public/build/`，以及 Tax 的 `out/` 和 `miraigrid-tax-amd64.tar`。Tax 这两个明确产物即便未被 `.gitignore` 忽略也可清理，其他目录仍要求 Git 忽略。所有路径都保护跟踪文件、限制在本 Runner 的已知工作区内，并拒绝穿过符号链接父目录；Git 检查失败会报告错误。

额外浏览器按记录的使用时间回收，不使用目录 mtime 推断闲置。前端完成钩子在删除 `node_modules` 前读取当前 Playwright 的浏览器清单，记录对应版本的使用；从未观察到使用的版本，从首次发现开始计时。

**不执行全局 Docker prune。** 业务容器、其他 Runner、无标签旧资源、Runner 自更新历史程序目录不自动清理；已有存量垃圾需一次性按归属审核处理。

## 预装环境

| 项目 | 预装 |
| --- | --- |
| `miraigrid-frontend` | Node 20.19.5、pnpm 10.15.1、Playwright 1.55.0 对应的 Chromium 和系统依赖 |
| `paymenter-private` | PHP 8.3、bcmath / curl / gd / intl / mbstring / pdo_mysql / pdo_sqlite / sqlite3 / openssl / tokenizer / xml / zip、Composer 2.8.12、Node 20 |
| `miraigrid-tax` | Go 1.23.12 |

基于官方 `ghcr.io/actions/actions-runner:2.338.2`，保留 Runner 自更新。Node / Go 接入 `setup-node` / `setup-go` 工具缓存，匹配版本且未开启 `check-latest` 时可复用。项目升级版本后需同步升级镜像。

应用 workflow 应检测所需 PHP 扩展和浏览器是否已就绪，再决定是否执行安装回退。`2026.11-r2` 预装 SQLite 的 PDO 驱动和 sqlite3 扩展，并在构建与 smoke test 中实际执行内存数据库查询，避免新 Runner 首次跑 PHP 套件时因 SQLite 缺失而重复安装。Playwright 版本一致且实际启动检测通过时可直接使用预装浏览器。Docker 自动回收还需要下面的归属标签。

## 要求

- Linux，Python 3、curl、jq、Docker Engine、Docker Compose v2。安装程序可在 Debian / Ubuntu 安装缺失的基础工具和 Docker；已有 Docker 缺少 Compose 时需先安装插件。
- 当前三个 workflow 使用 `X64`，应使用 x86_64 主机。发布镜像支持 amd64 / arm64，但 arm64 需另行审核应用 workflow。
- 4 GiB 内存机器先运行 1 个 Runner；后端 MariaDB 的 tmpfs 占内存，多 Runner 还可能争用固定端口。
- 该项目组合建议规划 40 GiB 以上总磁盘；20 GiB 机器需严格控制其他业务和构建峰值。缓存预算不能保证任意任务都不会占满磁盘。
- Docker socket 访问权等同主机管理权限，需控制组织 Runner 的仓库使用范围。
- 私有 BuildKit 要求能运行特权 Docker 容器的完整 VM。Proxmox LXC 请使用下述宿主模式，避免 AppArmor / 嵌套容器限制阻塞 Runner 启动。
- 保留本仓库目录，私有 BuildKit 需挂载这里的配置文件。

## 镜像发布

审核合并后，在 `main` 手动运行 **Publish runner runtime**，输入新版本如 `2026.11-r2`，发布到 `ghcr.io/miraigrid/miraigrid-runner-runtime:2026.11-r2`。已存在版本不能覆盖，更新时递增版本。GHCR 包须对 VPS 可拉取（公开包或配置只读包权限）。安装用管理 PAT 不用于镜像登录，也不保存到主机。更新默认镜像不会自动升级既有容器；现有 Runner 需显式传入 `--image`，保留注册、状态目录和依赖缓存后逐台重建。

可先在测试主机本地构建，无需发布：

```bash
docker buildx build --load -t miraigrid/runner-runtime:review .
```

## 安装与升级

```bash
sudo ./install.sh --name leaseweb-US
sudo ./install.sh --name leaseweb-US --image miraigrid/runner-runtime:review --cache-max-mb 3072
# Proxmox LXC：不创建特权 BuildKit，不等待它就绪
sudo ./install.sh --name lxc-runner --buildkit host
```

首次安装交互读取组织 Runner 管理 PAT，仅换取注册令牌。组织为 `Miraigrid`，默认附加标签 `miraigrid,docker`。不使用 `--replace` 覆盖同名 Runner，各注册名称必须唯一。

```text
/opt/miraigrid-runners/<slug>/          # 注册、程序、工作区、私有部署元数据
/opt/miraigrid-runner-cache/<slug>/     # 依赖缓存
<compose-project>_buildkit-state        # 独立构建缓存卷
```

新布局的升级：在空闲维护窗口执行 `install.sh --name 名称 --image 新版本`，复用注册、缓存预算和 Compose 项目。未指定 `--image` 保持原版本。升级重建容器，脚本会拒绝已有运行作业的容器；仍需确保维护窗口内 GitHub 不再派发任务。

`--buildkit private|host` 会保存在部署元数据中，后续升级沿用。`private` 加载 `compose.yml` 与 `compose.buildkit.yml`，启动前检查私有 BuildKit；`host` 只加载 `compose.yml`，清除私有 builder 选择，普通 CI 不依赖嵌套特权容器。从 private 切换 host 会停止本项目的 BuildKit，旧构建卷保留至卸载。宿主模式的 Docker 构建行为由宿主 / workflow 决定（Tax 的 LXC 流程可继续使用 `DOCKER_BUILDKIT=0`），宿主构建缓存不受私有 2 GB GC 配置管理，不做自动全局清理。

## 旧布局迁移

旧缓存位于容器可写层，不能直接 force-recreate。先查看计划：

```bash
sudo python3 migrate.py --container miraigrid-github-runner-bootstrap-runner-1
```

旧容器必须运行且空闲，以便可靠盘点缓存；已停机容器会明确拒绝，不会当成“缓存 0 字节”。只有确认目录不存在才能跳过，探测失败会中止。

计划显示目标目录、缓存复制量、临时空间与缺失镜像，不停止容器、不拉镜像。先构建或拉取 Runner 镜像；私有模式还须提前 `docker pull moby/buildkit:v0.20.2`。镜像未齐时 `readyToApply` 为 false，空间计划需在镜像拉取后重新检查，以计入实际镜像占用。确认 Runner 空闲且没有新任务派发后执行：

```bash
sudo python3 migrate.py --container miraigrid-github-runner-bootstrap-runner-1 --apply
# 本地镜像可加 --image miraigrid/runner-runtime:review
# LXC 可加 --buildkit host，不需要私有 BuildKit 镜像
```

过程：停止旧容器 → 复制缓存 → 在同一文件系统移动状态目录 → 修正程序链接和 PATH → 使用原注册启动新 Runner。看到新的 `Listening for Jobs` 才删除旧容器释放日志和可写层。失败恢复原路径、容器及重启策略，注册凭据不重新生成。

同时迁移 pnpm 默认 `/home/runner/.local/share/pnpm/store` 和旧状态目录 `.pnpm-store`。多个 store 相同内容合并，遇到同路径不同内容则回滚，不静默覆盖。旧挂载 store 在启动新 Runner 前隔离保存，失败可恢复，成功后删除重复副本。迁移期间 Compose 禁止自动拉镜像；回滚移除本次新建的 Compose 卷，空重启策略按 `no` 恢复。

临时空间要求为“待复制缓存 + 5 GiB”。例如只有约 3.7 GiB 空闲的 4837 会被拒绝，需要先审核释放旧 CI 资源或扩容。失败后的缓存副本保留供检查。容器配置备份仅在主机 `/root/miraigrid-runner-migration-*`，权限限制为 root。

## CI Docker 资源归属

自动回收要求资源同时带以下标签：

```bash
docker run ... \
  --label miraigrid.ci=true \
  --label "miraigrid.runner=$RUNNER_NAME" \
  --label "miraigrid.run=$GITHUB_RUN_ID" \
  --label "miraigrid.job=$GITHUB_JOB" \
  --label "miraigrid.attempt=$GITHUB_RUN_ATTEMPT" \
  IMAGE
```

网络、卷创建时同样加标签；构建镜像用 `docker build --label ...`。完成钩子只回收本次 run / job 已停止容器，运行中的服务由 workflow 收尾；空闲维护可回收本 Runner 孤儿容器。卷删除不加 force，Docker 保护被任意容器引用的卷。

现有后端 janitor 只有通用 `miraigrid.ci=true`，还需另行审核改为上述范围；本 PR 不改应用仓库。无标签 Tax 镜像、旧数据库卷、共享 BuildKit 缓存不会自动接管。显式选择其他 builder 的 workflow 不受本配置管理。

## 状态、维护和卸载

```bash
sudo ./status.sh --name leaseweb-US
sudo python3 manage.py maintain --name leaseweb-US          # 预览
sudo python3 manage.py maintain --name leaseweb-US --apply  # 空闲维护
sudo ./uninstall.sh --name leaseweb-US                      # 注销，保留依赖缓存
sudo ./uninstall.sh --name leaseweb-US --purge-cache        # 同时删除依赖缓存
sudo ./status.sh --legacy
```

卸载移除本项目 BuildKit 和构建缓存卷，不影响其他项目。注销失败则保留并恢复原 Runner。

默认不存 Docker 控制台日志。实时排查可用 `docker attach --sig-proxy=false 容器名`，配合 `docker inspect` 查看退出码和重启次数。如需临时持久化启动日志，可在维护窗口用个人 Compose override 设置 `json-file`、`max-size: 5m`、`max-file: "1"`，排查结束后恢复默认；无需保留两份。

## 验证

`Validate runner storage and runtime` 包括 shell 语法、缓存复用、低磁盘保护、工作区和 Docker 归属隔离、迁移回滚、两种 Compose 模式及断网工具链 / Chromium 冒烟测试。集成测试实际以 uid 1001 创建工作区，再通过 sudo 完成钩子验证清理；另用离线假注册和真实 Docker 检查停机拒绝、缓存冲突回滚、pnpm store 合并去重及凭据保留。PR 验证不注册或部署组织 Runner。工程师审核后，先迁移一台空间充足的机器跑完整项目 CI，再逐台推广；实际 LXC 宿主能力仍需在目标节点试点。
