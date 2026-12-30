# dev-infra

macOS 本机的 Docker 中间件开发栈：一条 `./dev` 命令管理 MySQL、Redis、Nacos、Kafka 等 24 个中间件服务。
JDK / Maven 等工具链留在本机，容器只跑中间件。**仅用于本机开发，不是生产编排。**

设计原则：**`compose.yaml` 是唯一编排事实源**。服务分组（profiles）、依赖拉起（`depends_on`）、
配置变更后的按需重建（Compose config-hash）全部交给 `docker compose` 原生完成；`./dev` 只做三件
Compose 不擅长的事：**生成强随机密钥、启动前预检/体检、安全读写 `.env`**，其余命令直接透传给 Compose。

## 前置条件

- Docker Desktop 或 Kiri，且 `docker compose version` 可用（Compose **>= 2.24.0**，兼容 2.x 与 5.x）
  - Kiri 用户若安装了 Homebrew 的 `docker` CLI 导致找不到 `docker compose`：执行 `kiri setup --use`，
    或把 Kiri 自带插件链到用户目录：`mkdir -p ~/.docker/cli-plugins && ln -s /Applications/Kiri.app/Contents/Resources/bin/cli-plugins/docker-compose ~/.docker/cli-plugins/docker-compose`
- Python 3.11+
- `./dev` 只用 Python 标准库，无需 `pip install` 任何运行依赖

## 5 分钟上手

```bash
./dev init      # 生成强随机密钥写入 .env（权限 0600）；已有 .env 时拒绝覆盖
./dev up        # 预检并启动默认组 core：mysql + redis（端口默认只绑定 127.0.0.1）
./dev ps        # 查看容器状态与端口映射（docker compose ps）
./dev doctor    # 全量体检：密钥、端口、内存、互斥槽位、匿名卷、MySQL 实际密码一致性
./dev down      # 移除本项目容器（保留数据卷与 .env）
```

更多用法：

```bash
./dev up nacos              # 启动单个服务；Compose 会自动拉起 depends_on 依赖
./dev up mq                 # 启动分组（profile 名）：自动展开该组全部服务
./dev up kafka --dry-run    # 跑预检并打印将执行的 docker compose 命令，不做变更
./dev up kafka --force      # 跳过端口与内存预算检查（密钥/host 检查仍执行）
./dev logs mysql -f         # 跟随日志（直接流式透传，永不超时截断）
./dev exec redis -- redis-cli ping   # 容器内执行命令（退出码原样透传）
./dev compose -- images     # 固定本项目名透传任意 docker compose 子命令（自动带 -p）
```

不确定参数时用 `./dev --help` 或 `./dev help <子命令>`（等价于 `./dev <子命令> --help`）。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `./dev init [--force] [--rotate]` | 生成 `.env`。`--force` 保留已有强密钥、补齐缺失项，并自动替换仍是 `change-me` 占位符的值；`--force --rotate` 重写全部密钥（**只改文件，不改运行中数据库密码**） |
| `./dev init --example` | 从 `spec.toml` + `compose.yaml` 默认值重新生成 `.env.example` |
| `./dev up [目标...]` | 预检通过后 `docker compose up -d --wait`。目标可为服务名或分组名（默认 `core`）。`--recreate` 强制重建 |
| `./dev down [目标...] [--force]` | 不带目标：移除整个项目容器并清理孤儿容器；带目标：先检查反向依赖，再 `stop` + `rm -f` 指定服务。均保留数据卷 |
| `./dev stop [目标...] [--force]` | 停止容器但不删除；不带目标时停止全部服务 |
| `./dev restart [目标...] [--recreate] [--force]` | 默认直接 `docker compose restart`（**不带目标时只重启当前运行中的服务**，不会把已停掉的服务拉起）；加 `--recreate` 则走完整预检 + `up --force-recreate`（`--force` 仅配合 `--recreate` 使用，用于跳过端口/内存检查） |
| `./dev pull [目标...]` | 拉取镜像（默认全部服务） |
| `./dev ps [-a]` | 透传 `docker compose ps`（含端口映射与健康状况） |
| `./dev logs <服务> [-f] [--tail N]` | 查看日志，支持 `-f` 持续跟随 |
| `./dev exec <服务> -- <命令...>` | 在容器内执行命令，退出码原样透传 |
| `./dev doctor` | 全量体检：密钥、端口、内存、互斥、匿名卷、MySQL 实际密码一致性、`.env.example` 同步、`.env` 未识别变量、Compose 版本；有 FAIL 时退出码为 1 |
| `./dev env` | 列出有效变量值（密钥脱敏为 `********`，未显式设置的端口变量显示 compose 默认值） |
| `./dev clean [--yes]` | 删除全部容器、网络与**数据卷**（不可逆，保留 `.env`）；非交互环境必须加 `--yes` |
| `./dev compose -- <参数...>` | 透传本项目 `docker compose` 子命令（固定 `-p` 与 `compose.yaml`、不注入 profile、不设超时）；拒绝 `-p`/`--project-name`、`-f`/`--file`、`--project-directory` 覆盖参数，跨项目或换编排文件请直接运行原生 `docker compose` |

## 关键概念

**目标与分组**
分组就是 `compose.yaml` 里的 `profile` 名：`db`、`mq`、`nacos`、`search`、`tx`、`observe`、`minio`、`rustfs`、
`nginx`、`caddy`、`admin`；没有写 `profiles` 的服务（`mysql`、`redis`）属于默认组 `core`。
`web`、`s3` 是**互斥槽位名**（用于声明二选一关系），不是 profile 分组名，分组名与各实现服务名保持一致。
启动依赖完全由 Compose 处理：例如 `./dev up mongo-express` 会自动先启动并等待健康的 `mongodb`。
停止/移除时若仍有运行中（含重启中/已暂停）的服务依赖目标，会拒绝执行并提示先停依赖方（确认无碍可加 `--force`）。

**预检与体检**
`up` 与 `restart --recreate` 前会检查：`.env` 存在且权限为 `0600`、Docker Compose 版本达标（>= 2.24.0）且 daemon 可连、
本次目标所需密钥齐全且强度合规、`BIND_ADDR`（仅 IPv4）与主机名合法、互斥槽位（`minio` 与 `rustfs` 二选一、`nginx` 与 `caddy` 二选一）、
镜像是否带版本 tag、无匿名卷，以及**端口冲突**与**内存预算**（Docker VM 内存 × 0.9，含活跃 + 本次目标服务）。
若 Compose 插件缺失、daemon 未启动或 `compose config` 解析失败，预检只报这一根因 FAIL 并短路，不会级联误报“未识别变量”或密钥问题。
端口冲突按**绑定地址重叠**判断（例如某进程只监听局域网网卡 IP 不会误判为占用 `127.0.0.1`），并在 lsof 漏报时用连接探测兜底；
占用服务状态为 `restarting` / `paused` 的容器同样计入活跃占用。`COMPOSE_PROJECT_NAME` 不会生效：所有内部 compose 调用都用 `-p`
固定项目名并剥离该环境变量，仅给出 WARN 提醒清理。`./dev compose` 同样硬锁本项目名与 `compose.yaml`，禁止用户参数再覆盖项目或文件。`--force` 只跳过端口与内存预算检查，安全项照常拦截。端口被占用时会指出
占用进程/Docker 容器（例如本机其它项目的 MySQL 占了 3306）并建议可用的替代端口变量值（如 `MYSQL_PORT=13306`）。

**Web 服务器（Nginx / Caddy 二选一）**
`./dev up nginx` 启动 nginx，`./dev up caddy` 启动 Caddy（两者 profile 分组名分别为 `nginx`、`caddy`）。
两者同属互斥槽位 `web`，默认都映射宿主机 `8080`
（分别由 `NGINX_PORT`、`CADDY_PORT` 控制），切换时先停掉另一个再启动：`./dev down nginx && ./dev up caddy`
（反向同理），访问地址不变。站点配置分别在 `config/nginx/conf.d/default.conf` 与 `config/caddy/Caddyfile`，
静态文件目录分别是 `config/nginx/html/` 与 `config/caddy/html/`。

**端口与 `.env`**
端口默认绑定 `127.0.0.1`。改端口在 `.env` 里设置对应的 `*_PORT`（或 RocketMQ broker 的固定端口映射）后重新
`./dev up <服务>`（配置有变化时 Compose 会自动只重建有变化的容器）。
修改 `NACOS_PORT` 时请**同时手动设置 `NACOS_GRPC_PORT=NACOS_PORT+1000`**（Nacos Java 客户端默认按 HTTP 端口 +1000
推导 gRPC 端口）；工具不再向子进程偷偷注入派生环境变量（那会干扰 Compose 自身的配置哈希），偏移不符时 `doctor` 会给 WARN。

**密钥与 MySQL 改密**
`compose.yaml` 中密码统一写作 `${VAR:-}` 占位，`.env` 缺失/密码不符**不会**影响 `down`、`stop`、`ps`、`logs` 排障。
`up` 所需密钥从各服务在 `compose.yaml` 里引用的变量与 `spec.toml` `[secrets.*]` 的交集自动推导，不需要在 `spec.toml` 里
为每个服务重复登记 `required_secrets`。

本机开发库的数据默认可丢弃，因此**不提供复杂的在线改密回滚流程**。如果改了 `.env` 里的 `MYSQL_ROOT_PASSWORD`
导致连不上已运行的库（`doctor` 会通过真实 `SELECT 1` 查出来并告警），最可靠的修法是重置本地数据卷：

```bash
# ⚠️ 会清空本地 MySQL 数据，执行前确认无需保留
./dev down mysql
docker volume rm dev-infra_mysql-data
./dev init --force --rotate   # 重写 .env 密钥（若只想统一改 MySQL 也可手动编辑 .env）
./dev up mysql                # 用新密码初始化全新数据卷
```

## 数据卷与内存约定

- 持久化数据统一使用命名卷；镜像自带 `VOLUME` 路径（如 Kafka 的 `/etc/kafka/secrets`、RocketMQ Dashboard 的 `/tmp`）
  用 `tmpfs` 或命名卷覆盖，避免每次重建产生匿名卷。预检和 `doctor` 会检查本地已拉取镜像的 `VOLUME` 覆盖情况。
- 所有服务 `mem_limit` 合计约 19g，常见 Docker VM 内存（如 8 GiB）装不下全部。**按需启动分组或服务，不要一次全起。**

## 输出与退出码

人类可读输出：错误、预检问题与进度提示走 stderr，正常结果走 stdout；`env`、`doctor`/预检问题列表与 Python
异常（`DevError`/`UsageError`）回显中的密钥值统一脱敏为 `********`。`up`/`logs`/`exec`/`compose` 等 `passthrough`
命令直接继承终端流式输出，不经过 Python 字符串缓冲与脱敏（Docker 自身日志如需隐藏密钥请由服务配置保证）。
退出码非常简单：

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功（`doctor` 只有 WARN 无 FAIL 也返回 0） |
| `1` | 预检阻断（含 `doctor` 有 FAIL 项）、配置错误或变更命令失败 |
| `2` | 参数/用法错误（含 `init --rotate` 未加 `--force`、`restart --force` 未加 `--recreate`、`exec` 未给命令等）；非交互 `clean` 未加 `--yes` 属于拒绝执行，返回 1 |
| 其它 | `exec` / `logs` / `compose` 透传子进程的真实退出码 |

## 项目结构

```text
compose.yaml      唯一编排事实源（镜像、profiles 分组、depends_on、端口、mem_limit、健康检查、卷）
spec.toml         补充声明：11 项密钥的生成/强度规则 + 互斥槽位（s3、web）
.env.example      环境变量模板（./dev init --example 生成并提交）
dev               入口脚本（检查 Python >= 3.11 后调用 devinfra.cli.main）
devinfra/
  docker.py       薄 subprocess 封装、只读 compose 配置读取、本机端口/内存探测
  envfile.py      spec.toml 解析、密钥生成/强度规则、.env 保真编辑与原子写入
  preflight.py    预检与 doctor 纯函数规则 + 采集编排（只报 FAIL/WARN）
  cli.py          原生 argparse 子命令与生命周期透传
scripts/smoke.sh  隔离环境下的真实 Docker 端到端冒烟测试（随机项目名，支持并发）
scripts/update_compose_fixture.py  在临时目录隔离导出 5 服务 compose 测试切片（脱敏、路径归一化，支持 --check）
mise.toml         本地与 CI 共用的检查任务表（仅 [tasks]，不锁工具版本）
tests/            单元测试（纯函数传 dict + 可复现 compose JSON fixture + 临时文件与 subprocess 边界实测）
docs/             中间件踩坑说明（pitfalls.md）与维护者实现笔记（implementation-notes.md）
```

## 开发与测试

本地与 CI 共用 `mise.toml` 里的任务，无需建 `.venv`：

```bash
mise run check   # 一次跑齐 ruff check/format、basedpyright、单测、shellcheck、rumdl、.env.example/fixture 同步与 compose config
mise run smoke   # 需 Docker 运行中：在临时目录用随机项目名与随机空闲端口验证真实生命周期，自动清理
```

也可以单独跑 `mise run test`、`mise run lint`、`mise run fixture-check` 等单项任务。工具版本不写入仓库：CI 通过
`mise use -g shellcheck@latest rumdl@latest` 安装 shell/Markdown 检查工具，`ruff` 与 `basedpyright` 用
`uvx` 运行并带 `UV_EXCLUDE_NEWER='7 days'` 冷静期；为保证该冷静期在配置了国内 PyPI 镜像的机器上也生效，
这两个 `uvx` 任务显式使用官方 PyPI 索引（部分镜像的 simple 索引缺少上传时间字段，会导致 uv 过滤掉全部版本）。
测试与脚本任务直接调用 `python3`，不触发 `uv run` 自动创建 `.venv` / `uv.lock`。

改了 `compose.yaml` 后运行 `python3 scripts/update_compose_fixture.py` 同步 fixture，提交前 `mise run fixture-check` 可检查是否漏更。

CI 分三组任务：`quality` 跑上述 `mise run check`；`unit` 在 Python 3.11/3.12/3.13 矩阵跑 `mise run test`；`smoke` 用
`nginx -t`、`caddy validate`、`promtool check config` 校验三份服务配置后跑 `mise run smoke`。

中间件兼容性细节见 [docs/pitfalls.md](docs/pitfalls.md)；维护者实现约定见 [docs/implementation-notes.md](docs/implementation-notes.md)。
