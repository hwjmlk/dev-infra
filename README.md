# dev-infra

通用 Java 开发中间件栈。不隶属于任何项目，纯本机基础设施——工具链（JDK / Maven）仍留在本机。

## 快速开始

```bash
cp .env.example .env    # 首次：复制模板并改密码
make up                 # 启动默认栈（MySQL + Redis）
make up P="mq"         # 叠加消息队列
make ps                 # 看状态
make urls               # 打印已启动服务的访问地址
make help               # 看全部命令
```

## 分组

> 命令一览用 `make help` 看最快。下面这张表是分组与服务的关系。

| 分组 | 服务 | 启动命令 |
| ---- | ---- | -------- |
| 默认 | MySQL 8.4 / Redis 7.4 | `make up` |
| `db` | PostgreSQL 17.6 / MongoDB 8.3 / mongo-express | `make up P="db"` |
| `nacos` | Nacos 3.2.4 | `make up P="nacos"` |
| `mq` | RabbitMQ 4.4 / Kafka 4.3.1 / RocketMQ 5.3.2 + UI | `make up P="mq"` |
| `search` | Elasticsearch 8.15.3 / Kibana 8.15.3 | `make up P="search"` |
| `tx` | Seata 2.0.0 | `make up P="tx"` |
| `observe` | Prometheus / Grafana | `make up P="observe"` |
| `minio` | MinIO（S3） | `make up P="minio"` |
| `rustfs` | RustFS（S3，与 MinIO 二选一） | `make up P="rustfs"` |
| `web` | Nginx | `make up P="web"` |
| `admin` | Portainer / Adminer / RedisInsight | `make up P="admin"` |

可叠加：`make up P="mq search"`

> **分组原则**：**谁依赖谁就放同一组**，每个 profile 都能独立启动。
> 反例（踩过）：`mongo-express` 依赖 `mongodb`，若把它放 `admin` 组而 `mongodb` 在 `db` 组，
> 开 `admin` 会报 `depends on undefined service "mongodb"`；
> 给 `mongo-express` 写 `profiles: ["admin","db"]` 也**没用**——compose 不会因为某服务横跨多组
> 就自动激活它依赖所在的组。故 `mongo-express` 归入 `db` 组。

## 端口与控制台一览

宿主机端口（左）→ 容器内标准端口（右）。改端口去 `.env`，各变量见 `.env.example` 注释。
`make urls` 可随时打印**当前已启动**服务的访问地址，免翻本表。

| 服务 | 宿主机端口 | 访问地址 |
| ---- | ---------- | -------- |
| MySQL | 3306 | `localhost:3306` |
| Redis | 6379 | `localhost:6379` |
| PostgreSQL | 5432 | `localhost:5432` |
| MongoDB | 27017 | `mongodb://localhost:27017` |
| Nacos | `${NACOS_PORT:-8848}` | http://localhost:8848/nacos |
| RabbitMQ 管理台 | 15672 | http://localhost:15672 |
| Kafka | 9092 | `localhost:9092` |
| Kafka UI | `${KAFKA_UI_PORT:-8899}` | http://localhost:8899 |
| RocketMQ namesrv / broker | 9876 / 10911 | 客户端连 `localhost:9876` |
| RocketMQ Dashboard | `${ROCKETMQ_DASHBOARD_PORT:-8082}` | http://localhost:8082 |
| Elasticsearch | 9200 | http://localhost:9200 |
| Kibana | 5601 | http://localhost:5601 |
| Seata RPC | `${SEATA_PORT:-8091}` | Netty RPC；控制台需临时加 7091 端口映射 |
| Prometheus | `${PROMETHEUS_PORT:-9099}` | http://localhost:9099 |
| Grafana | `${GRAFANA_PORT:-3000}` | http://localhost:3000 |
| MinIO API / 控制台 | 19090 / 19091 | http://localhost:19091 |
| RustFS API / 控制台 | 19000 / 19001 | http://localhost:19001 |
| Nginx | `${NGINX_PORT:-8080}` | http://localhost:8080 |
| Portainer | `${PORTAINER_PORT:-9000}` | http://localhost:9000 |
| Adminer | `${ADMINER_PORT:-8090}` | http://localhost:8090 |
| RedisInsight | `${REDIS_INSIGHT_PORT:-5540}` | http://localhost:5540 |
| mongo-express | `${MONGO_EXPRESS_PORT:-8081}` | http://localhost:8081 |

## 常用操作

```bash
make ps                 # 状态（含未启动的 profile）
make urls               # 打印已启动服务的访问地址
make logs S=mysql      # 跟踪日志
make restart S=mysql   # 重启单个服务
make pull               # 拉取镜像
make down               # 停止（保留数据）
make clean              # 停止 + 删除所有数据卷（不可逆，会二次确认）
make config             # 展开最终配置，排查变量插值
make validate           # 校验配置语法 + 弱密码检测
```

## 约定

- 密码等敏感配置在 `.env`（已 gitignore），模板是 `.env.example`（会提交）。
- compose 里标了 `:?` 的变量是**必填**，缺了会直接报错而不是静默用空值。
- **不要在 `.env` 里写 `COMPOSE_PROJECT_NAME`**：项目名由 `compose.yaml` 顶层的 `name: dev-infra` 决定，而 `.env` 里的 `COMPOSE_PROJECT_NAME` 优先级更高，两处不一致会让卷前缀悄悄改名（表现为「数据卷找不到 / 凭空多出一堆空卷」）。
- 不设 `restart` 策略：Docker Desktop 重启后不自动拉起，按需 `make up`。
- `mem_limit` 是防单个服务吃满内存的上限，按本机内存调。
- 日志已配轮转（`10m × 3`），不会无限增长。
- 端口左边宿主机、右边容器内标准端口；容器间用服务名互访（`mysql:3306`）。
- 与项目内的 `docker-compose.dev.yml` 可能抢 3306/6379，用本栈前先停那个。
- MinIO 与 RustFS **二选一**，别同时开。

## 文件

```text
compose.yaml        编排文件（唯一，含 profile 分组与服务级踩坑注释）
Makefile            命令封装（up/urls/logs/validate…）
.env                真实密码（gitignore）
.env.example        模板（提交）
config/nginx/       Nginx 站点配置与静态文件
config/prometheus/  Prometheus 抓取配置
config/rocketmq/    RocketMQ broker.conf
```

改 Nginx / Prometheus / RocketMQ 配置：改 `config/` 下 bind mount 指向的文件，然后 `make restart S=<服务>`。

---

## 附录

### Spring Boot 3 / 4 兼容性

**本栈同时兼容 Boot 3 与 Boot 4，不需要拆成两套。**

Boot 3↔4 的差异在**客户端库版本**（由各项目自己的依赖管理决定），而这里是**服务端**——两种项目用各自客户端连同一个服务端即可：

| 项目 | 客户端 | 连本栈的 |
| ---- | ------ | -------- |
| Boot 3（SCA 2022/2023） | nacos-client 2.x | Nacos 3.2.4 ✅ |
| Boot 4（SCA 2025） | nacos-client 3.x | Nacos 3.2.4 ✅ |
| Boot 3 | seata 2.0.0 客户端 | Seata 2.0.0 ✅ |
| Boot 4 | seata 2.5.0 客户端 | Seata 2.0.0 ✅（实测握手成功） |

依据：Nacos 官方升级手册的「3.x 服务端 × 客户端兼容性」矩阵（2.x / 3.x 客户端均兼容；1.x 客户端在 3.2 起已不兼容，但 Boot 3+ 不用 1.x）。

**唯一需要注意的例外**：某个 Boot 3.0/3.1 老项目若还锁在 **seata 1.x 客户端**，与 2.0.0 服务端的兼容性官方说法不一致（协议是否默认协商到 `SEATA_V2`）。解决办法：把该项目客户端升到 `2.x`；实在升不动就单独再起一个 1.x 的 Seata 服务端（用独立 profile 隔离）。

### 版本策略

- **应用直连的中间件钉死版本**：MySQL / PostgreSQL / MongoDB / Redis / RabbitMQ / Kafka / RocketMQ / Nacos / Seata / Elasticsearch。版本差异会直接反映到项目行为。
  - 钉法统一到 **minor**（如 `redis:7.4`、`postgres:17.6`），不用裸 major tag（`redis:7` 会随 minor 漂移）；纯管理台（如 RedisInsight）可 latest。
- **Elasticsearch 与 Kibana 版本号必须完全一致**，否则连不上。
- **不要用 `latest`**。尤其 `seataio/seata-server:latest` 里装的是 1.8.1-SNAPSHOT（1.x 老快照），与 2.x 客户端跨大版本。

### 镜像 tag 与启动验证状态（2026-10-05 全量实测）

**22 个镜像引用全部 `docker pull` 实测有效**，**23 个服务全部实际启动过**（分 4 批）：

| 镜像 | tag | 来源 |
| ---- | --- | ---- |
| `prom/prometheus` | `v3.15.0` | GitHub release |
| `grafana/grafana` | `13.2.3` | GitHub release（去掉 v 前缀） |
| `portainer/portainer-ce` | `2.45.1` | GitHub release |
| `adminer` | `6.1.1` | GitHub release |
| `mongo-express` | `1.0.2` | GitHub release（跳过 rc 预发布） |
| `provectuslabs/kafka-ui` | `v0.7.2` | GitHub release |
| `apacherocketmq/rocketmq-dashboard` | `2.1.0` | GitHub release |
| `pgsty/minio` | `RELEASE.2026-08-04T00-00-00Z` | 本机镜像 label |
| `rustfs/rustfs` | `1.0.1` | 本机镜像 label |
| `nginx` | `1.31.6` | 本机镜像 `NGINX_VERSION` |
| `redis/redisinsight` | `latest` | 仓库改名取不到版本，纯管理台不钉 |

实测结论（全部服务均已验证可正常响应）：

```text
postgres   pg_isready -> accepting connections      mongodb   ping -> 1
nginx      nginx -t -> successful                   seata      控制台 7091 -> 200
minio      /minio/health/live -> alive              nacos      /nacos/ -> 200
grafana    /api/health -> 200                       prometheus /-/healthy -> 200
portainer  / -> 200                adminer  / -> 200
redisinsight / -> 200rabbitmq / -> 200
kafka      实际建/删 topic 成功（KRaft 可用）          kafka-ui  / -> 200
elasticsearch  集群 green、版本 8.15.3                 kibana     / -> 302
rocketmq   broker 注册到 namesrv 成功rocketmq-dashboard / -> 200
```

> **本机装不下全量**：全部服务 `mem_limit` 合计 **18.75GB**，而本机 Docker VM（Kiri）只有 **7.8GB**，
> 同时开必被OOM Kill。所以验证是**分 4 批**做的
> （db+tx+minio+web / nacos+observe+admin / search / mq），每批起完验证→关闭→下一批。
> 想全开请在 Docker Desktop 里调高内存上限。

> **两个镜像命名坑（都踩过）**：
>
> 1. **label里的版本号 ≠ Docker tag 名**。rustfs 镜像 label 写 `version=v1.0.1`，
>    但 Hub 上 tag 是 `1.0.1`，写 `v1.0.1` 报 `not found`。
> 2. **仓库名也会变**。RedisInsight 官方镜像已迁到 `redis/redisinsight`，
>    写 `redisinsight/redisinsight` 报
>    `pull access denied... repository does not exist`（不是 tag 问题）。
>
> 排查时**必须区分**「引用无效」和「网络不通」：
> `not found` / `manifest unknown` / `does not exist` / `access denied` = 引用写错；
> `Bad Gateway` / `timeout` = 网络问题，**不代表 tag 不存在**。

### RocketMQ 的三个坑（排查花了不少时间）

1. **挂store 卷会让broker 必定exit 255**。日志末尾是
   `NullPointerException at ScheduleMessageService.configFilePath`。
   用 `docker run` 二分定位（唯一变量=挂不挂 store 卷）：
   挂 → 必崩，**且与 broker.conf 内容无关**（连镜像自带的纯 6 项配置也一样崩）；
   不挂 → `boot success` 且能注册到 namesrv。故 compose 里**故意不挂** store 卷。
2. **`command` 必须用官方关键字**。镜像 `ENTRYPOINT=./docker-entrypoint.sh` 按第一个参数分派：
   `$1 == nameserver|broker|controller` → exec 对应脚本；否则 → `exec "$@"`。
   写 `sh mqbroker ...` 会落到 else 分支、绕过官方配置加载路径。
3. **dashboard 容器内监听 8082 而非镜像 EXPOSE 的 8080**。实测日志
   `Tomcat started on port 8082`，容器内 curl 8080 返回 000。
   所以映射要写 `:8082`，写 `:8080` 连不上。
4. **brokerIP1 不能写 docker-mac-net.local**（2026-12-20 实测）：
   该 DNS 名只在 Docker Desktop VM 内注册，OrbStack/Kiri 容器内解析失败（rc=6），
   表现为 broker 注册成功但发消息全部 `RemotingConnectException`。
   改用 `host.docker.internal`（容器/宿主机都解析），实测 Producer 全部 SEND_OK。
