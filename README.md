# dev-infra

通用 Java 开发中间件栈：macOS + Docker Desktop / Kiri 的本机基础设施。工具链（JDK / Maven）
留在本机，容器只跑 MySQL、Redis、Nacos、Kafka 等中间件。不是生产编排。

## 快速开始

```bash
./dev init     # 生成 .env（随机密钥，权限 0600）；已有 .env 时拒绝覆盖
./dev up       # 默认栈 core：MySQL + Redis（仅绑定 127.0.0.1）
./dev doctor   # 体检：密钥 / 端口 / 内存 / 镜像 / compose 约定 / 元数据
./dev urls     # 当前运行中服务的地址
./dev help     # 全部命令与选项
```

前置条件：Docker（Compose v2）与 Python 3.11+。`./dev` 仅用标准库，无第三方依赖。

## 项目结构

```text
compose.yaml        运行时事实源：23 个服务的镜像、端口、内存、依赖、profile、healthcheck
catalog.toml        展示元数据唯一事实源：URI / UI / 互斥组 / allow_latest
dev                 唯一入口（薄启动器）
devinfra/           CLI 实现（标准库）
  __init__.py       包版本
  errors.py         面向用户的 DevError（CLI 打印不带 traceback）
  envfile.py        .env 解析、脱敏、密钥说明
  facts.py          Compose 事实快照、变量/端口/依赖图
  catalog.py        catalog.toml 加载
  checks.py         密钥/端口/内存/镜像/不变量/元数据检查
  docker_cli.py     Docker/Compose 调用、缓存与批量端口发现
  commands.py       子命令实现与输出
  cli.py            参数解析与命令分发
config/             Nginx / Prometheus / RocketMQ 静态配置与模板
docs/pitfalls.md    踩坑与兼容说明
tests/              单元测试与隔离冒烟测试
.env.example        必填密钥模板
pyproject.toml      ruff / mypy / basedpyright 静态检查配置（测试用 stdlib unittest）
```

`./dev` 是 Docker Compose 的薄封装：起停、依赖顺序、健康等待、profile 激活交给
`docker compose` 原生能力；脚本负责目标展开、策略检查、地址查询与日常命令。
展示元数据只存在于 `catalog.toml`，`./dev doctor` 会校验它与 `compose.yaml` 一致。

## 命令

| 命令 | 说明 |
| --- | --- |
| `./dev up [目标...]` | 启动服务或分组（默认 `core`）；`--dry-run` 只做检查并打印计划，`--force` 跳过端口与内存检查，`--wait-timeout N` 调整等待秒数 |
| `./dev down [目标...]` | 停止并移除容器与网络（保留数据卷）；`--force` 忽略反向依赖保护 |
| `./dev stop [目标...]` | 仅停止容器；`--force` 忽略反向依赖保护 |
| `./dev restart <服务...>` | 重启现有容器；`--recreate` 按当前 `.env`/compose 重建 |
| `./dev ps` | 全部服务状态（含未创建/已停止）；`--json` |
| `./dev urls [目标...]` | 服务地址，默认仅运行中服务；`--all` 显示全部，`--json` |
| `./dev env` | 变量默认值、当前值与来源（密钥按名称脱敏）；`--json` |
| `./dev versions` | 服务镜像与版本；`--json` |
| `./dev doctor` | 只读体检；`--json` |
| `./dev logs <服务> [-f] [--tail N]` | 查看日志 |
| `./dev exec <服务> -- <命令...>` | 容器内执行命令；TTY 自动 `-it`，非 TTY 用 `-T`，透传真实退出码 |
| `./dev pull [目标...]` | 拉取镜像（缺省为全部服务） |
| `./dev init [--force] [--rotate-secrets]` | 生成或补齐 `.env`；`--force` 保留已有密钥，`--rotate-secrets` 显式轮换全部密钥 |
| `./dev clean` | 删除全部容器、网络与数据卷（不可逆，需输入 `yes` 确认；`--yes` 跳过） |
| `./dev compose -- <参数...>` | 逃生口：透传 `docker compose`（不强制注入 profile） |
| `./dev help [主题]` | 无参显示全部命令；带主题显示该命令帮助 |

```bash
./dev up mq                       # RabbitMQ + Kafka + RocketMQ 及各自 UI
./dev up kafka kafka-ui           # 只起 Kafka 与 Kafka UI
./dev up mq search                # 目标可叠加多个分组
./dev restart mysql --recreate    # 使 .env / compose 变更生效
```

## 约定

### 服务与分组

- 服务名（`mysql`、`kafka`）和分组名（即 profile：`db`、`mq`、`nacos`、`search`、`tx`、
  `observe`、`minio`、`rustfs`、`web`、`admin`）都可作为目标；无 profile 的 `mysql`、`redis`
  属于默认组 `core`。没有 `all` 预设，按需选择。
- 只启动显式选中的服务，不会顺带起同组其它服务；`./dev up kafka-ui` 会自动带上依赖的 `kafka`。
- `db` 组包含 `mongodb`、`mongo-express`、`postgres`。`mongo-express` 依赖 `mongodb`，已启用
  Basic Auth：用户名 `MONGO_EXPRESS_USER`（默认 `admin`），密码复用 `MONGO_ROOT_PASSWORD`。
- `minio`（镜像 `pgsty/silo`）与 `rustfs` 互斥，同时选中会被拒绝。

### 护栏与恢复

- 启动前检查：缺密钥、弱密钥、端口被占（含项目内端口冲突）、内存超预算、`latest` 镜像违规、
  互斥组同时选中、compose 约定或元数据不一致。任一失败即拒绝并给出修复命令。
- 内存预算 = Docker VM 内存 × 0.9，`mem_limit` 之和为保守上限估算；`--force` 只越过端口与内存检查。
  全套 23 个服务 `mem_limit` 合计约 18.75g，常见 8 GiB VM 预算约 7.05g，**不能一次全起**，
  按分组或服务按需启动。
- `doctor` 在缺少或弱 `.env` 时仍输出完整报告；`versions/ps/urls/env` 不因 `.env` 缺失失败；
  `down/stop/clean` 在必填变量缺失时用占位环境完成 Compose 解析，仍可清理已有容器。
- 占位环境仅用于拆除/只读/日志场景：`restart --recreate` 在缺必填密钥时拒绝并提示 `./dev init`；
  `./dev compose` 不注入占位环境，缺密钥时由 Compose 自然报错，避免用假密码创建容器。
- `BIND_ADDR`、`INFRA_HOST`、`ROCKETMQ_HOST` 在调用 `docker compose config` 前先做合法性校验；
  `doctor` 配置读取失败时保留原始根因。

### 配置与生效方式

- 敏感配置放在 `.env`（已 gitignore）；`.env.example` 只列 11 项必填密钥并提交。
- `compose.yaml` 中标 `:?` 的变量为必填，缺失时 `docker compose config` 直接报错。
- 数据面端口默认标准值；除 RocketMQ broker 的 10911/10909/10912 外均参数化为 `${VAR:-默认值}`，
  冲突时在 `.env` 覆盖（如 `MYSQL_PORT=13306`）。
- 所有端口默认只绑定 `127.0.0.1`（`BIND_ADDR` 只接受 IPv4，如 `127.0.0.1`、`0.0.0.0`；
  写主机名或 `localhost` 会被 Compose 拒绝）。需要局域网访问时在 `.env` 设置
  `BIND_ADDR=0.0.0.0` 与 `INFRA_HOST=<宿主机 LAN IP>`；`./dev urls` 与 Kafka 广播地址使用
  `INFRA_HOST`（默认 `localhost`）。RocketMQ broker 广播地址独立由 `ROCKETMQ_HOST` 控制
  （默认 `host.docker.internal` 供容器内 dashboard 访问）；宿主机客户端需在 `/etc/hosts`
  添加 `127.0.0.1 host.docker.internal`，或设置 `ROCKETMQ_HOST=<LAN IP>` 并暴露端口。
- 修改 `.env` 的端口/密码/`BIND_ADDR`/`INFRA_HOST`/`ROCKETMQ_HOST` 或 `compose.yaml` 的镜像/环境后，需
  `./dev up <服务>` 或 `./dev restart <服务> --recreate` 重建容器（`--recreate` 会先做启动前检查）；
  仅 `./dev restart` 复用旧容器环境。
  `config/nginx`、`config/prometheus`、`config/rocketmq` 为 bind mount，改完 `./dev restart <服务>` 生效。
- 不要设置 `COMPOSE_PROJECT_NAME`：项目名由 `compose.yaml` 顶层 `name: dev-infra` 决定，
  不一致会让卷前缀悄悄改名。
- 容器间用服务名互访（`mysql:3306`）；容器访问宿主机用 `host.docker.internal`。
- 不设置 `restart` 策略：Docker 重启后不自动拉起，按需 `./dev up`。
- RocketMQ 数据不持久化（broker 故意不挂 store 卷），`./dev down` 后数据丢失。

### 版本策略

固定到稳定分支的当前 patch（LTS / 长期维护线 / stable），不追大版本与刚发布的新分支：
MySQL 8.4.13（8.4 LTS）、Redis 8.2.13、PostgreSQL 18.7、MongoDB 8.3.18、RabbitMQ 4.4.2-management、
Kafka 4.3.2、Elasticsearch/Kibana 9.5.8、Seata 2.6.0.jdk21、Prometheus v3.13.7（LTS）、
Grafana 13.4.0、RustFS 1.0.7、nginx 1.30.9（stable）、Portainer 2.45.6、Adminer 6.3.2、
RedisInsight 3.12.0。所有镜像均钉到具体版本（`catalog.toml` 的 `allow_latest` 为空），
`./dev versions` 可查看当前清单。

### compose 书写规约

- 一个服务只写一个 `profile`（分组与展示都以它为准）。
- `healthcheck` 写在服务块内；无法命令式探活的服务用 `healthcheck: disable: true`（如 `portainer`）。
- 每个服务必须有 `mem_limit` 与 `logging` 轮转。
- 以上约定及 `catalog.toml` 与 `compose.yaml` 的一致性由 `./dev doctor` 校验。
- 新增服务：在 `compose.yaml` 添加定义；需要连接串或 UI 地址展示时在 `catalog.toml` 补表项。

### 安全

本机开发栈。管理台（Adminer、Kafka UI、RocketMQ Dashboard、RedisInsight 等）大多无内置鉴权；
Elasticsearch/Kibana 为本地开发关闭 security；Portainer 挂载 `docker.sock` 等价宿主机 root 权限。
请勿在不可信网络将 `BIND_ADDR` 设为 `0.0.0.0`。

## 文档

- `docs/pitfalls.md`：各中间件的实测踩坑、兼容性与配置细节。
- `docs/review-2026-12-22.md`：深度审查报告、问题定位、稳定版本决策与真实 Docker 测试记录。
