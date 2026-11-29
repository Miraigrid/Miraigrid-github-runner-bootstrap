# Miraigrid GitHub Runner Bootstrap

为 Miraigrid 前端、后端和 Tax 提供持久化 Docker Runner。下载缓存复用，临时目录及时清理，缓存超过预算时淘汰。每个 Runner 使用独立状态、依赖缓存和 BuildKit。

## 存储策略

| 内容 | 默认策略 |
| --- | --- |
| Runner / BuildKit 控制台日志 | Docker `logging: none`，不写本地容器日志 |
| GitHub 作业日志和测试结果 | 正常上传 GitHub |
| Runner `_diag` | 每文件 1 MiB、保留 1 天；维护时关闭的日志合计最多 32 MiB，跳过打开的文件 |
| npm / pnpm / Composer / Go / 工具下载缓存 | 独立挂载；总磁盘小于 32 GiB 时预算 3 GiB，其他为 6 GiB |
| 浏览器 | 链接到镜像内预装版本；额外下载的旧版本在闲置超过 7 天且空间不足时清理 |
| 工作区 | 作业结束仅删除三个已知仓库中被 Git 忽略、没有跟踪文件的依赖目录和编译输出 |
| 临时文件 | `/cache/tmp`，空闲时清理 |
| Docker 构建缓存 | 私有 BuildKit，GC 目标 2 GB，最低空闲目标 5 GB |
| 有归属标签的 CI Docker 资源 | 只清理本 Runner 资源，保留被使用的镜像及最近 2 个闲置镜像 |
| 新任务保护 | 清理后不足 5 GiB 或不足磁盘 20% 空闲时，开始钩子失败，阻止继续执行任务步骤 |

这些是维护回收目标，不是文件系统硬配额。运行中的任务、下载、镜像、BuildKit GC 以及近期浏览器版本可能暂时超过预算。每分钟的维护在没有 `Runner.Worker` 时运行；开始钩子与维护使用同一把锁。取消作业后，空闲维护仍可回收本 Runner 的孤儿资源。

空间充足且未超预算时不删除缓存。超预算后按使用情况淘汰整个缓存类别，避免随机删除文件破坏 pnpm / Go 索引；下次需要时重新下载。`node_modules` / `vendor` 会删除，包下载缓存保留。

**不执行全局 Docker prune。** 业务容器、其他 Runner、无标签旧资源、Runner 自更新历史程序目录不自动清理；已有存量垃圾需一次性按归属审核处理。

## 预装环境

| 项目 | 预装 |
| --- | --- |
| `miraigrid-frontend` | Node 20.19.5、pnpm 10.15.1、Playwright 1.55.0 对应的 Chromium 和系统依赖 |
| `paymenter-private` | PHP 8.3、bcmath / curl / gd / mbstring / pdo_mysql / openssl / tokenizer / xml / zip、Composer 2.8.12、Node 20 |
| `miraigrid-tax` | Go 1.23.12 |

基于官方 `ghcr.io/actions/actions-runner:2.338.2`，保留 Runner 自更新。Node / Go 接入 `setup-node` / `setup-go` 工具缓存，匹配版本且未开启 `check-latest` 时可复用。项目升级版本后需同步升级镜像。

本仓库不删除应用 workflow 的安装步骤：重复执行 apt / PHP setup 仍可能访问网络。Playwright 版本一致时可直接使用预装浏览器。Docker 自动回收还需要下面的归属标签。

## 要求

- Linux，Python 3、curl、jq、Docker Engine、Docker Compose v2。安装程序可在 Debian / Ubuntu 安装缺失的基础工具和 Docker；已有 Docker 缺少 Compose 时需先安装插件。
- 当前三个 workflow 使用 `X64`，应使用 x86_64 主机。发布镜像支持 amd64 / arm64，但 arm64 需另行审核应用 workflow。
- 4 GiB 内存机器先运行 1 个 Runner；后端 MariaDB 的 tmpfs 占内存，多 Runner 还可能争用固定端口。
- 该项目组合建议规划 40 GiB 以上总磁盘；20 GiB 机器需严格控制其他业务和构建峰值。缓存预算不能保证任意任务都不会占满磁盘。
- Docker socket 访问权等同主机管理权限，需控制组织 Runner 的仓库使用范围。
- 保留本仓库目录，BuildKit 需挂载这里的配置文件。

## 镜像发布

审核合并后，在 `main` 手动运行 **Publish runner runtime**，输入新版本如 `2026.11-r1`，发布到 `ghcr.io/miraigrid/miraigrid-runner-runtime:2026.11-r1`。已存在版本不能覆盖，更新时递增版本。GHCR 包须对 VPS 可拉取（公开包或配置只读包权限）。安装用管理 PAT 不用于镜像登录，也不保存到主机。

可先在测试主机本地构建，无需发布：

```bash
docker buildx build --load -t miraigrid/runner-runtime:review .
```

## 安装与升级

```bash
sudo ./install.sh --name leaseweb-US
sudo ./install.sh --name leaseweb-US --image miraigrid/runner-runtime:review --cache-max-mb 3072
```

首次安装交互读取组织 Runner 管理 PAT，仅换取注册令牌。组织为 `Miraigrid`，默认附加标签 `miraigrid,docker`。不使用 `--replace` 覆盖同名 Runner，各注册名称必须唯一。

```text
/opt/miraigrid-runners/<slug>/          # 注册、程序、工作区、私有部署元数据
/opt/miraigrid-runner-cache/<slug>/     # 依赖缓存
<compose-project>_buildkit-state        # 独立构建缓存卷
```

新布局的升级：在空闲维护窗口执行 `install.sh --name 名称 --image 新版本`，复用注册、缓存预算和 Compose 项目。未指定 `--image` 保持原版本。升级重建容器，脚本会拒绝已有运行作业的容器；仍需确保维护窗口内 GitHub 不再派发任务。

## 旧布局迁移

旧缓存位于容器可写层，不能直接 force-recreate。先查看计划：

```bash
sudo python3 migrate.py --container miraigrid-github-runner-bootstrap-runner-1
```

计划显示目标目录、缓存复制量和临时空间，不停止容器、不拉镜像。事先构建或拉取新镜像，确认 Runner 空闲且没有新任务派发后执行：

```bash
sudo python3 migrate.py --container miraigrid-github-runner-bootstrap-runner-1 --apply
# 本地镜像可加 --image miraigrid/runner-runtime:review
```

过程：停止旧容器 → 复制缓存 → 在同一文件系统移动状态目录 → 修正程序链接和 PATH → 使用原注册启动新 Runner。看到新的 `Listening for Jobs` 才删除旧容器释放日志和可写层。失败恢复原路径、容器及重启策略，注册凭据不重新生成。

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

## 验证

`Validate runner storage and runtime` 包括 shell 语法、缓存复用、低磁盘保护、工作区和 Docker 归属隔离、迁移路径回滚、Compose 校验，以及断网工具链 / Chromium 冒烟测试。PR 验证不注册或部署组织 Runner。工程师审核后，先迁移一台空间充足的机器跑完整项目 CI，再逐台推广。
