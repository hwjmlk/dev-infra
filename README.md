# dev-infra

macOS 本机的 Docker 中间件开发栈：一条 `./dev` 命令管理 MySQL、Redis、Nacos、Kafka 等 23 个服务。
JDK / Maven 等工具链留在本机，容器只跑中间件。**仅用于本机开发，不是生产编排。**

## 前置条件

- Docker Desktop 或 Kiri（Docker Compose v2）
- Python 3.11+
- `./dev` 只用 Python 标准库，无需安装任何依赖

## 5 分钟上手

```bash
./dev init      # 按 spec.toml 生成 .env（强随机密钥，权限 0600）；已有 .env 时拒绝覆盖
./dev up        # 启动默认组 core：mysql + redis（只绑定 127.0.0.1）
./dev urls      # 查看运行中服务的访问地址（取容器实际端口）
./dev doctor    # 体检：密钥、host、端口、内存、互斥槽位、匿名卷、MySQL 凭据一致性
./dev down      # 停止并移除容器（保留数据卷）
```

更多用法：

```bash
./dev up nacos              # 按服务名启动（自动带上前置依赖）
./dev up mq                 # 按分组启动：kafka + rocketmq + rabbitmq
./dev up mysql --dry-run    # 只做预检并打印将执行的 compose 命令，不改动任何东西
./dev logs mysql -f         # 跟随日志
./dev exec redis -- redis-cli ping
./dev clean --yes           # 删除全部容器、网络与数据卷（不可逆）
```

不确定某个命令有哪些参数时，看 `./dev help` 或 `./dev help <命令>`。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `./dev up [目标...]` | 启动服务或分组（默认 `core`）。`--dry-run` 只预检预览；`--force` 跳过端口与内存检查；`--auto-fix-ports` 启动前自动修正联动的端口变量（`--dry-run` 仅预览不写 `.env`） |
| `./dev down [目标...]` | 停止并移除容器（保留数据卷）。不带参数作用于整个项目；`--force` 忽略反向依赖保护 |
| `./dev stop [目标...]` | 只停止容器，不删除 |
| `./dev restart <目标...>` | 重启现有容器；`--recreate` 按 `up` 的完整流程重建（含预检与后置验证） |
| `./dev pull [目标...]` | 拉取镜像（默认全部 23 个服务） |
| `./dev ps` | 查看全部服务状态、端点与配置是否同步 |
| `./dev urls [目标...]` | 查看访问地址，默认只显示运行中的服务；`--all` 显示全部 |
| `./dev diff [目标...]` | 对比期望与实际：配置（hash+端口）、镜像 ID、健康状态三维是否漂移 |
| `./dev doctor [--fix-ports]` | 体检；`--fix-ports` 会把写错的联动端口变量修正并写回 `.env` |
| `./dev env` | 列出变量当前有效值（密钥脱敏）与来源 |
| `./dev versions` | 列出各服务镜像版本、内存与分组 |
| `./dev logs <服务> [-f] [--tail N]` | 查看日志；`-f` 跟随直到 Ctrl-C |
| `./dev exec <服务> -- <命令...>` | 在容器内执行命令，退出码原样透传 |
| `./dev init [--force] [--rotate-secrets]` | 生成或补齐 `.env`；`--force` 保留已有配置；`--rotate-secrets` 只重写文件里的密钥，不改数据库密码 |
| `./dev init --example` | 重新生成 `.env.example` 模板 |
| `./dev rotate-secret mysql [--new-password PW] [--old-password PW] [--dry-run]` | 在线修改 MySQL 密码：验证旧密码 → 库内改密 → 写 `.env` → 重建容器 → 新密码验证；中途失败自动回滚 |
| `./dev clean [--yes] [--dry-run]` | 删除全部容器、网络与数据卷；非交互环境必须加 `--yes` |
| `./dev compose -- <参数...>` | 直接透传任意 `docker compose` 命令（不注入 profile，不设内部超时） |
| `./dev help [命令]` | 查看全部命令或某个命令的帮助 |

## 关键概念

**目标：服务名或分组**
服务名（如 `mysql`、`nacos`）和分组名（profile：`db`、`mq`、`nacos`、`search`、`tx`、`observe`、
`minio`、`rustfs`、`web`、`admin`，以及默认组 `core`）都可以作为目标。
`up` 会自动补齐依赖；`down` / `stop` 只作用于你点名的目标，如果运行中的服务依赖它，会拒绝并提示，除非加 `--force`。

**启动前预检**
`up` 和 `restart --recreate` 执行前会检查：目标服务所需密钥是否齐全且足够强、`BIND_ADDR` / host 配置是否合法、
端口是否被占用、内存预算是否够用、互斥槽位是否冲突。
`--force` 只跳过端口与内存检查，不会跳过密钥、host、项目名或互斥槽位。

**端口与 `.env`**
所有端口默认只绑定 `127.0.0.1`。端口被占用时，在 `.env` 里改对应的 `*_PORT` 即可。
Nacos 的 `NACOS_GRPC_PORT` 与 `NACOS_PORT` 有 `+1000` 的联动关系：不写时会自动派生，写错时
`./dev doctor --fix-ports` 或 `./dev up nacos --auto-fix-ports` 会帮你改回来。
改完 `.env` 后，需要 `./dev up <服务>` 或 `./dev restart <服务> --recreate` 才会生效。

**密钥与 MySQL 改密**
密钥保存在 `.env`（已 gitignore，权限 0600），模板 `.env.example` 由 `spec.toml` 生成并提交。
`./dev doctor` 会用 `.env` 里的密码实际登录运行中的 MySQL 验证是否一致。
改 MySQL 密码用 `./dev rotate-secret mysql`（在线改库并同步 `.env` 与容器）；
`./dev init --force --rotate-secrets` 只改文件不改库，仅适合准备删卷重建的场景。

**数据卷与匿名卷**
持久化数据统一使用顶层声明的命名卷；镜像自带的 `VOLUME` 路径（如 Kafka 的 `/etc/kafka/secrets`、
RocketMQ Dashboard 的 `/tmp`）用 `tmpfs` 覆盖，不产生匿名卷。
`./dev doctor` 与 `./dev up` / `./dev restart --recreate` 预检会检查 compose 匿名挂载以及镜像 `VOLUME` 是否被命名卷或 `tmpfs` 覆盖，未覆盖会直接阻断启动；运行中容器若已挂载匿名卷会给出 WARN。

**互斥槽位与内存**
`minio` 与 `rustfs` 只能二选一。内存预算为 Docker VM 内存 × 0.9；23 个服务合计约 18.75g，
不要一次全起，按需选择服务或分组。

## 输出格式与退出码

- 默认输出人类可读文本；步骤进度和日志走 stderr，最终结果走 stdout。
- `--json`（等同 `--output json`）：成功和失败都向 stdout 输出单个合法 JSON 对象：

  ```json
  { "ok": true, "command": "up", "data": {}, "error": null }
  ```

  失败时 `ok=false`，`error` 含 `{code, message}`；预检失败时附带 `error.findings`，每项含
  `code` / `severity` / `subject` / `title` / `message` / `fix`。
- 变更命令加 `--stream jsonl`：输出 NDJSON 事件流（`step_started` / `output_line` / `step_finished`），
  最后一行固定是 `type="result"` 的结果对象；输出中的密钥明文会被替换为 `********`。
- `logs` / `exec` / `compose` 是直接透传子进程输出的命令，不支持 `--json` / `--output` / `--stream`，传入会返回用法错误（退出码 2）。
- 交互确认被取消（如 `clean` 输入 `no`）时按失败处理：退出码 1，`error.code` 为 `cancelled`。
- 端口偏移 `port_offsets` 的 `base` / `target` 必须为 1–65535 且 `target > base`，写错会在加载 `spec.toml` 时报错（退出码 3）。

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功（`diff` 只要对比成功即返回 0，漂移状态看数据里的 `state`） |
| `1` | 预检未通过，或 `doctor` 有阻断项 |
| `2` | 参数/用法错误 |
| `3` | `spec.toml` 格式或字段错误 |
| `4` | Docker / Compose 不可用 |
| `5` | Compose 变更或密码轮换失败（结果状态见输出中的 `status`） |
| `6` | 项目锁冲突（有另一个变更命令正在运行） |
| 其它 | `exec` / `logs` / `compose` 透传子进程的退出码 |

## 安全与注意事项

- 本机开发栈：管理台大多没有鉴权，Elasticsearch/Kibana 关闭了 security，Portainer 挂载了 `docker.sock`。
  不要在不可信网络上把 `BIND_ADDR` 设为 `0.0.0.0`。
- `rocketmq-broker` 不挂数据卷，`down` 后消息会丢失。
- 变更命令会在项目锁内串行执行，防止并发修改互相踩踏；`--dry-run` 与只读 `doctor` 使用共享锁，可与只读操作并发。
- 执行失败不会自动重试副作用命令；超时状态会标记为 `unknown`，先用 `./dev diff` / `./dev ps` 核实。

## 项目结构

```text
compose.yaml      23 个服务的编排定义（镜像、端口、依赖、健康检查、内存上限）
spec.toml         领域清单：变量规则、密钥要求、凭据变量（credential_var）、互斥槽位、端口偏移、endpoints
.env.example      环境变量模板（由 spec.toml + compose.yaml 生成）
dev               唯一入口脚本
devinfra/
  domain/         纯领域逻辑：规格解析、策略规则、执行计划、diff、Finding 文案
  ports.py        对外的端口接口定义（Protocol）
  adapters/       docker compose / docker 探测 / .env 读写 / 文件锁的具体实现
  app/            用例编排：观测、预检、事务执行、密钥初始化与轮换、查询
  cli/            参数解析、命令表、输出渲染与退出码
config/           Nginx / Prometheus / RocketMQ 静态配置与模板
docs/             维护者文档：中间件踩坑与 CLI 实现笔记
tests/            128 个单元与契约测试
```

## 开发与测试

```bash
python3 -m pip install -r requirements-dev.txt
ruff check devinfra tests
ruff format --check devinfra tests
basedpyright
python3 -m unittest discover -s tests -v
```

测试覆盖领域纯函数、规则与文案、适配器与文件锁、事务与密码轮换回滚、CLI 输出契约；
CI 还会跑无 `.env` 的 `docker compose config -q`、`.env.example` 同步检查与真实 Docker 冒烟。

中间件相关的问题与兼容性说明见 [docs/pitfalls.md](docs/pitfalls.md)；
CLI 内部实现约定与踩坑原因见 [docs/implementation-notes.md](docs/implementation-notes.md)。
