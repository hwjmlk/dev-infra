# dev-infra 踩坑与兼容说明

`compose.yaml` 中各中间件在 macOS + Docker Desktop / Kiri 下的实测注意事项。
运行时事实以 `compose.yaml` 为准，密钥生成规则与互斥槽位声明在 `spec.toml`；通用约定见 `README.md`。

## 版本策略

- 所有镜像钉到**稳定分支的当前 patch**（LTS / 长期维护线 / stable），不追大版本与刚发布的新分支；
  具体版本以 `compose.yaml` 为准；预检/`doctor` 会对 `latest` 或无 tag 镜像给出 WARN。

## Docker Compose 环境

- 要求 `docker compose version` >= 2.24.0（兼容 2.x 与 5.x）。Homebrew 单独安装的 `docker` CLI 默认不带 Compose 插件；
  若本机用 Kiri 作为 Docker daemon，可运行 `kiri setup --use`，或创建软链接接入 Kiri 自带插件：
  `mkdir -p ~/.docker/cli-plugins && ln -sf /Applications/Kiri.app/Contents/Resources/bin/cli-plugins/docker-compose ~/.docker/cli-plugins/docker-compose`。
- `./dev` 的所有内部 compose 命令都显式传 `-p <项目名>` 并剥离环境变量 `COMPOSE_PROJECT_NAME`（包括 `./dev compose -- ...`），
  防止 shell 或 `.env` 里残留的 `COMPOSE_PROJECT_NAME` 把 `down -v` 指到别的项目而误删容器与数据卷。
  `./dev compose` 还会拒绝后置 `-p`/`--project-name`、`-f`/`--file`、`--project-directory` 覆盖参数（返回退出码 2），
  需要跨项目或换编排文件时请直接执行原生 `docker compose`。

## RocketMQ

- namesrv 的 `command` 用官方关键字 `nameserver`；broker 由于需要先从模板生成 `broker.conf`，不能简单
  传关键字给 ENTRYPOINT，而是用 `bash -c` 包装、显式生成配置后 `exec` 镜像内 `mqbroker`（若写 `sh mqbroker`
  不带 `-c` 指定配置路径，会因 `ScheduleMessageService.configFilePath` 为空触发 NPE，exit 255）。
- 启动脚本
  检查 `/home/rocketmq/rocketmq-*` 目录存在，并用 `ROCKETMQ_HOST`（默认 `host.docker.internal`，
  与 `INFRA_HOST` 解耦）生成 `brokerIP1`。
- `brokerIP1` 不能填容器内网 IP（172.x），否则宿主机客户端连不上（表现为 namesrv 正常、broker
  已起但发消息超时）；`docker-mac-net.local` 在 Kiri 容器内解析失败。也不能填 `localhost`：宿主机
  可连，但容器内 `rocketmq-dashboard` 会连到它自己，报 `RemotingConnectException`。
- 默认 `host.docker.internal` 在 Kiri 容器内可解析（网关地址），但**宿主机本身通常无法解析**。
  宿主机上的 Java 客户端有两种访问方式：
  1. 推荐：宿主机 `/etc/hosts` 增加 `127.0.0.1 host.docker.internal`（不影响容器内 DNS）；
  2. 备选：`.env` 设置 `BIND_ADDR=0.0.0.0` 与 `ROCKETMQ_HOST=<宿主机 LAN IP>`（同时设置
     `INFRA_HOST` 同值供宿主机 Kafka 客户端使用），供局域网访问。
  `./dev doctor` 在显式设置 `ROCKETMQ_HOST` 或 broker 运行时检查宿主机能否解析并给出 WARN。
- 故意不挂 `/home/rocketmq/store` 卷：挂载会导致 broker exit 255，本地调试数据留在容器可写层，
  `./dev down` 后丢失。
- `rocketmq-dashboard` 容器内实际监听 **8082**（不是镜像 EXPOSE 的 8080）；镜像自带 `VOLUME /tmp`，
  用 `tmpfs: /tmp` 覆盖避免匿名卷。
- broker 的 10911 写入 `broker.conf` 广播，10909/10912 由 `rocketmq-dashboard` 经
  `host.docker.internal` 访问，三者宿主机映射均固定不可覆盖；冲突时需停止占用进程。
- `rocketmq-dashboard` 同时依赖 `rocketmq-namesrv` 与 `rocketmq-broker`（均 `service_healthy`），
  单独 `./dev up rocketmq-dashboard` 会自动带起 namesrv 与 broker，避免出现空集群页面。

## Kafka

- 4.x 只支持 KRaft（ZK 已在 4.0 移除）；使用 `apache/kafka` 镜像。镜像入口只读取 `CLUSTER_ID`
  （**不是** `KAFKA_CLUSTER_ID`，写错会被忽略），必须写死为 `5L6g3nShT-eMCtK--X86sw` 以匹配已有
  数据卷内 `meta.properties` 的 `cluster.id`；否则启动时 cluster.id 不一致或第二次启动 exit 1。
- `QUORUM_VOTERS` 主机名必须是容器服务名 `kafka`；`ADVERTISED_LISTENERS` 同时提供内网
  `kafka:29092` 与宿主机 `${INFRA_HOST:-localhost}:${KAFKA_PORT:-9092}`；`LISTENERS` 必须同时包含
  CONTROLLER(9093) 与 PLAINTEXT(29092)。
- healthcheck 必须走内部 PLAINTEXT listener `localhost:29092`：若用 `localhost:9092`，覆盖
  `KAFKA_PORT` 后广播地址变成 `localhost:<KAFKA_PORT>`，容器内无监听，健康检查会超时。
- 镜像自带的 `/etc/kafka/secrets`、`/mnt/shared/config` 用 tmpfs 挂掉，避免产生匿名卷。

## Nacos

- Nacos 3.x 强制鉴权，缺少 `NACOS_AUTH_TOKEN` 等必填变量会启动失败；`NACOS_AUTH_TOKEN` 需为 Base64
  且解码后至少 32 字节（`./dev init` 按 `spec.toml` 的 `generator = "base64"` 生成 48 字节随机值）。
  compose.yaml 中密钥写作 `${VAR:-}` 而非 `${VAR:?}`：缺密钥只在 `./dev up` 或 `./dev restart --recreate`
  预检中按目标服务实际引用的密钥变量自动推导并拦截，因此 `down`/`stop`/`clean`/`ps` 在 `.env` 缺失或不完整时仍可用。
- 3.2+ 服务端不兼容 nacos-client 1.x；Boot 3+ 使用 2.x/3.x 客户端不受影响。
- 探活使用 gRPC 9848 的 TCP 端口（控制台 8848 需鉴权，302/401 不适合做健康判据）。
- **gRPC `+1000` 端口偏移**：Nacos Java 客户端默认按 `HTTP 端口 + 1000` 推导 gRPC 端口（除非显式指定客户端
  gRPC 端口或偏移参数）。容器内始终监听 `8848`/`9848`，但宿主机映射若把 `NACOS_PORT` 改成 `18848` 而保留
  `NACOS_GRPC_PORT=9848`，客户端会尝试连接宿主机 `19848` 而失败。修改 `NACOS_PORT` 时必须同步设置
  `NACOS_GRPC_PORT=NACOS_PORT+1000`；`./dev doctor` 会对不满足 +1000 的情况给出 WARN。
- 控制台默认账号密码若仍为 `nacos/nacos`，请首次登录后修改。

## 数据库

- **PostgreSQL 18+**：镜像改为 `pg_ctlcluster` 布局，卷必须挂到 `/var/lib/postgresql`，挂
  `/var/lib/postgresql/data` 会直接拒绝启动。
- **MySQL**：8.4 为 LTS 线，固定 `8.4.13`；healthcheck 通过 `MYSQL_PWD` 环境变量配合
  `mysqladmin ping`，避免密码暴露在进程参数。
- **Redis**：`command` 用 `sh -c 'exec redis-server --requirepass "$$REDIS_PASSWORD" ...'`，
  密码不出现在 `docker compose config` 与容器 argv；容器环境变量本身仍可见（本机开发可接受）。
- **MongoDB**：固定 `8.3.18`（当前稳定线 patch）。MongoDB 不能直接降级大版本：现有数据卷
  FCV 为 8.3 时用 `mongo:8.0.x` 启动会 exit 62（`UPGRADE PROBLEM ... version "8.3"`）。如确需
  降到 8.0，必须先用 8.3 启动并执行
  `db.adminCommand({setFeatureCompatibilityVersion: "8.0", confirm: true})`，再切换 8.0 镜像。
- **mongo-express**：`MONGO_ROOT_PASSWORD` 会直接拼进 mongo-express 的 MongoDB URL，必须使用
  URL-safe 字符（`./dev init` 生成值满足，`doctor` 也会校验）。已启用 Basic Auth，用户名
  `MONGO_EXPRESS_USER`（默认 `admin`），密码复用 `MONGO_ROOT_PASSWORD`。healthcheck 必须探活
  `/status`（鉴权前返回 200），探活 `/` 会被 Basic Auth 拦成 401 导致始终 unhealthy。

## 对象存储

- 官方 `minio/minio` 已下架，改用社区版 `pgsty/silo`（保留官方 entrypoint 与 `MINIO_*` 变量）；
  与 `rustfs` 二选一，互斥槽位定义在 `spec.toml` 的 `[slots.s3]`，同时选中会被 `./dev up` 拒绝。
- `rustfs` 保持 1.0 稳定线（`1.0.7`），Docker Hub tag 不带 `v` 前缀；宿主机默认 19000/19001
  （9000 留给 Portainer）。`.env` 中变量名保持 `RUSTFS_ROOT_USER`/`RUSTFS_ROOT_PASSWORD` 兼容
  既有配置，compose 内映射为镜像已支持的 `RUSTFS_ACCESS_KEY`/`RUSTFS_SECRET_KEY`。

## Web 服务器（Nginx / Caddy）

- `nginx`（`1.30.9`）与 `caddy`（`2.11.9`）是同一角色的二选一实现，互斥槽位 `web` 定义在 `spec.toml`；
  两者的 profile 分组名分别为 `nginx` 与 `caddy`（`web` 是槽位名不是 profile 名，`./dev up nginx` 或 `./dev up caddy` 启动）。
  同时启用或运行会被 `./dev up` 以槽位冲突拒绝。两者默认都映射宿主机 `8080`（`NGINX_PORT`/`CADDY_PORT`），
  切换时先 `./dev down nginx` 再 `./dev up caddy`（反向同理），访问地址保持不变。
- Caddy 配置在 `config/caddy/Caddyfile`（bind mount 到 `/etc/caddy/Caddyfile`），静态根 `/srv` 对应
  `config/caddy/html`。站点地址写 `:80` 只提供 HTTP，不触发自动 HTTPS（避免本地自签证书告警）；
  `admin off` 关闭容器内 2019 管理端口，改配置后执行 `./dev restart caddy` 重新加载。
- 官方 `caddy:2.11.9` 镜像未声明 `VOLUME`，不会产生匿名卷；`/data`、`/config` 分别挂命名卷
  `caddy-data`、`caddy-config`，保留以后启用 HTTPS 时的证书与状态。镜像为 Alpine，健康检查用自带的
  `wget` 请求 `http://127.0.0.1:80/` 做 HTTP 探活。
- 反向代理到宿主机服务与 nginx 一样使用 `host.docker.internal`（不是 `localhost`）。

## 健康检查与日志

- MySQL 用 `mysqladmin ping`（密码走 `MYSQL_PWD`）；mongo-express 用 `/status`；Kafka 用内部
  listener `localhost:29092`；nacos / rocketmq-namesrv / broker / seata / nginx 采用 TCP 端口探活，
  caddy 用 `wget` HTTP 探活 `/`；这些只说明服务已监听，不代表业务完全就绪，需要强就绪保证时结合日志与业务探活。
- 所有服务统一 `json-file` 日志轮转：单文件 10m、最多 3 个，避免日志无限增长。

## 可观测与其它

- Prometheus 固定 `v3.13.7`（LTS 线）；默认只抓自身，抓取宿主机上的 Spring Boot 应用时使用
  `host.docker.internal:8080`，并确认应用开启
  `management.endpoints.web.exposure.include=prometheus`。
- 端口被占用时优先在 `.env` 覆盖对应 `*_PORT`（RocketMQ broker 的 10911/10909/10912 固定除外，见上）。
- 全套服务 `mem_limit` 合计约 19g，远大于常见 Docker VM 内存预算（8 GiB VM 预算约
  7.05g），不要试图一次全起；按 profile/服务分组启动。
