# dev-infra 踩坑与兼容说明

`compose.yaml` 中各中间件在 macOS + Docker Desktop / Kiri 下的实测注意事项。
运行时事实以 `compose.yaml` 为准，展示元数据以 `catalog.toml` 为准；通用约定见 `README.md`。

## RocketMQ

- `command` 必须使用官方关键字（`nameserver` / `broker`），不能写 `sh mqbroker`；镜像 ENTRYPOINT
  按 `$1` 分派，写错会绕过配置加载路径，broker 启动即 exit 255
  （`ScheduleMessageService.configFilePath` NPE）。
- broker 需要由模板生成 `broker.conf`，因此用 `bash -c` 包装后 `exec` 镜像内 `mqbroker`。启动脚本
  检查 `/home/rocketmq/rocketmq-*` 目录存在，并用 `INFRA_HOST` 生成 `brokerIP1`。
- `brokerIP1` 不能填容器内网 IP（172.x），否则宿主机客户端连不上（表现为 namesrv 正常、broker
  已起但发消息超时）；默认 `host.docker.internal`，`docker-mac-net.local` 在 Kiri 容器内解析失败。
- 故意不挂 `/home/rocketmq/store` 卷：挂载会导致 broker exit 255，本地调试数据留在容器可写层，
  `./dev down` 后丢失。
- `rocketmq-dashboard` 容器内实际监听 **8082**（不是镜像 EXPOSE 的 8080）；镜像自带 `VOLUME /tmp`，
  用 `tmpfs: /tmp` 覆盖避免匿名卷。
- broker 主端口 10911 写入 `broker.conf` 广播，固定不可改；冲突时需停止占用进程。

## Kafka

- 4.x 只支持 KRaft（ZK 已在 4.0 移除）；使用 `apache/kafka` 镜像，`CLUSTER_ID` 必须写死，
  否则第二次启动时卷内 `meta.properties` 冲突，直接 exit 1。
- `QUORUM_VOTERS` 主机名必须是容器服务名 `kafka`；`ADVERTISED_LISTENERS` 同时提供内网
  `kafka:29092` 与宿主机 `${INFRA_HOST:-localhost}:${KAFKA_PORT:-9092}`；`LISTENERS` 必须同时包含
  CONTROLLER(9093) 与 PLAINTEXT(9092)。
- 镜像自带的 `/etc/kafka/secrets`、`/mnt/shared/config` 用 tmpfs 挂掉，避免产生匿名卷。

## Nacos

- Nacos 3.x 强制鉴权，缺少 `NACOS_AUTH_TOKEN` 等必填变量会启动失败；`NACOS_AUTH_TOKEN` 需为 Base64
  且解码后至少 32 字节（`./dev init` 生成 48 字节随机值）。
- 3.2+ 服务端不兼容 nacos-client 1.x；Boot 3+ 使用 2.x/3.x 客户端不受影响。
- 探活使用 gRPC 9848 的 TCP 端口（控制台 8848 需鉴权，302/401 不适合做健康判据）。
- 控制台默认账号密码若仍为 `nacos/nacos`，请首次登录后修改。

## 数据库

- **PostgreSQL 18+**：镜像改为 `pg_ctlcluster` 布局，卷必须挂到 `/var/lib/postgresql`，挂
  `/var/lib/postgresql/data` 会直接拒绝启动。
- **MySQL**：healthcheck 通过 `MYSQL_PWD` 环境变量配合 `mysqladmin ping`，避免密码暴露在进程参数。
- **MongoDB / mongo-express**：`MONGO_ROOT_PASSWORD` 会直接拼进 mongo-express 的 MongoDB URL，
  必须使用 URL-safe 字符（`./dev init` 生成值满足，`doctor` 也会校验）。mongo-express 已启用
  Basic Auth，用户名 `MONGO_EXPRESS_USER`（默认 `admin`），密码复用 `MONGO_ROOT_PASSWORD`。

## 对象存储

- 官方 `minio/minio` 已下架，改用社区版 `pgsty/silo`（保留官方 entrypoint 与 `MINIO_*` 变量）；
  与 `rustfs` 二选一，互斥组定义在 `catalog.toml`，同时选中会被 `./dev up` 拒绝。
- `rustfs` 的 Docker Hub tag 不带 `v` 前缀；宿主机默认 19000/19001（9000 留给 Portainer）。

## 健康检查与日志

- MySQL 用 `mysqladmin ping`（密码走 `MYSQL_PWD`）；nacos / rocketmq-namesrv / broker / seata /
  nginx 采用 TCP 端口探活，只说明端口已监听，不代表业务完全就绪，需要强就绪保证时结合日志与业务探活。
- 所有服务统一 `json-file` 日志轮转：单文件 10m、最多 3 个，避免日志无限增长。

## 可观测与其它

- Prometheus 默认只抓自身；抓取宿主机上的 Spring Boot 应用时使用 `host.docker.internal:8080`，
  并确认应用开启 `management.endpoints.web.exposure.include=prometheus`。
- 端口被占用时优先在 `.env` 覆盖对应 `*_PORT`（RocketMQ 10911 除外，见上）。
