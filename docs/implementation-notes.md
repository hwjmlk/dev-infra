# dev-infra 实现笔记（维护者向）

面向使用者的命令说明见 `README.md`，中间件兼容踩坑见 `docs/pitfalls.md`。这里只记录改 `devinfra/` 时
容易踩回去的真实教训。

## 架构约定：Compose 能做的，绝不重写

- 本项目曾经是五层整洁架构（`domain/app/adapters/ports` + Protocol 接口 + 内存 Fake），代码膨胀近三倍，
  修回归的提交比写功能的还多。现在固定为 4 个扁平模块：`docker.py`、`envfile.py`（无业务依赖的底层）→
  `preflight.py`（依赖前两者）→ `cli.py`（依赖前三者）。**单向依赖，不要引入环，不要加 Protocol/Fake 层。**
- `docker compose up` 原生解析 `depends_on`（自动启动依赖并等待健康检查）与配置哈希（只重建配置变化的容器）。
  不要再写自己的 `ExecutionPlan`、依赖调度器或配置哈希 `diff`。
- **分组展开要在 Python 侧把组名展开成具体服务名**：如果直接执行 `docker compose --profile mq up -d`，
  Compose 会把无 profile 的 `core` 服务（mysql/redis）也一起拉起（未声明 profile 的服务默认始终启用）。
  展开成具体服务名并带 `--profile '*'` 后，`docker compose up` 只启动点名的服务及其 `depends_on` 依赖。
- **定向 `down <目标>` 用 `stop` + `rm -f`**：原生 `docker compose down` 不接收服务名，作用是整个项目
  （会拆掉项目网络/其它容器）。不带目标的 `down` 才直接调 `docker compose down --remove-orphans`。
- 停止/重启时不自算 `stop_grace_period`（compose JSON 里它是纳秒整数）：直接让 Compose 读 yaml 里的
  `stop_grace_period` 自己处理。

## 子进程与终端边界（真实 IO 的坑）

- **绝不自动重试变更命令**：`.env` 的 `BIND_ADDR=localhost` 会让 `docker compose` 报 `invalid IP address`。
  只有只读的 `config` / `config --environment` 允许用 `SAFE_HOST_OVERRIDES` 重读一次以输出体检报告；
  `up`/`exec`/`stop` 等绝不自动重试（非幂等的 `exec` 重试可能执行两次）。
- **流式透传命令必须继承终端、永不超时**：`logs -f`、交互式 `exec`、`./dev compose` 与 `up` 走
  `docker.passthrough()`（`subprocess.run` 默认继承 stdin/stdout/stderr，`timeout=None`）。不要改成管道捕获
  后自己转发线程（容易产生孤儿孙进程占用管道导致 EOF 卡死）。非交互探活命令走 `docker.run()` 且 stdin 给 `DEVNULL`。
- **非 TTY 环境 `exec` 自动加 `-T`**：`sys.stdin.isatty()` 为 False 时给 `compose exec` 传 `-T`，否则 CI 报
  `the input device is not a TTY`。`exec` 退出码直接作为 `./dev` 退出码返回。
- **验证 MySQL 密码绝不用 `mysqladmin ping`**：错误密码它同样返回退出码 0（`Access denied` 也算“服务活着”）。
  `docker.mysql_auth_ok` 用 `docker exec -i -e MYSQL_PWD <容器> mysql ... -e "SELECT 1"`，密码只经环境变量
  传递（`-e MYSQL_PWD` 只写变量名，明文不进 argv 与宿主机 `ps`）。`ERROR 1045`/`Access denied` 判 `False`，
  容器未运行/不可达判 `None`（不误报密码不一致）。

## compose.yaml / compose config 数据细节

- **端口字符串不能 `rsplit(":", 2)`**：`${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306` 里的 `:-` 本身带冒号。
  用正则 `\$\{([A-Za-z_][A-Za-z0-9_]*):-\d+\}:(\d+)` 直接匹配 `端口变量` 与 `容器端口` 段。
- **`config --format json` 的数字字段常是字符串**：`mem_limit` 形如 `"1073741824"`，`published` 是 `"13306"`。
  用 `int(...)` 转换（并处理缺省/非数字区间串），不要假设是 int 直接比较。
- **镜像 `VOLUME` 覆盖必须同时算 `tmpfs`**：compose 的 `tmpfs:` 在 JSON 中是服务顶层独立字段，不在 `volumes` 数组里。
  之前只查 `volumes[].target` 把 Kafka `/etc/kafka/secrets` 误报成未覆盖。`docker.image_volumes` 只 inspect 本地
  已拉取的镜像（inspect 失败返回空），绝不在预检时顺手触发镜像 `pull`。多个服务统一走
  `docker.image_volumes_batch`（一次 `docker image inspect` 拿全部镜像，任一未拉取时回退逐个），避免逐服务起子进程。
- **识别本项目占用端口走结构化字段，不回读展示文案**：`docker.published_ports()` 直接返回
  `(宿主端口, 容器名, compose 项目标签)`，由 `docker_owner_map` / `project_owned_ports` 两个纯函数分别生成
  外部占用描述与归属服务表（不要先生成中文描述再用正则反向解析，极易出匹配 bug）。项目标签与
  `compose.yaml` 顶层 `name:` 必须完全相等，否则冒烟项目的 `dev-infra-smoke` 会被当成 `dev-infra`，
  导致真实外部端口冲突被跳过。
- **`config --environment` 只含显式设置的环境变量**（shell + `.env`），不含 `${VAR:-默认}` 的默认值；
  展示有效默认值时回退到 `envfile.compose_var_defaults()`（从 `--no-interpolate` 原始串解析 `${VAR:-default}`）。
- **不要给子进程注入派生端口环境变量**：以前把 `NACOS_GRPC_PORT = NACOS_PORT + 1000` 注入 `docker compose`
  子进程 env，一旦 `config` 与 `up` 某处注入不一致，Compose 算出的 `config-hash` 就会假漂移。现在派生逻辑已删，
  只在 doctor 里 WARN 提醒用户在 `.env` 显式写 `NACOS_GRPC_PORT`；容器重建与否交给 Compose 原生 config-hash。
- **项目名以 `compose.yaml` 顶层 `name:` 为准**：`.env` 或进程环境里设 `COMPOSE_PROJECT_NAME` 会改项目前缀和
  数据卷名，预检作为 FAIL 拦截（doctor 为 WARN）。

## `.env` 写入与密钥

- 写 `.env` 一律走 `envfile.write_atomic`（同目录 `mkstemp` → `fchmod 0600` → 写完后 `os.replace`），写完清理
  `docker._config_cache`；`.env.example` 权限为 `0644`。
- **`.env` 文本解析全仓库只保留 `envfile.parse_dotenv_line` / `parse_dotenv` 一处实现**：必须处理 `KEY="val" # 注释`
  （先找闭合引号再确认其后只有空白或 `#` 注释），否则引号残留进值会让 `BIND_ADDR` 等校验误报；双引号内的
  `\"`、`\$`、`\\`、`\n`、`\t`、`\r` 转义要与 `docker compose config --environment` 语义一致（可用带转义的值
  与 `format_env_value` 做往返测试）。不要再去 `preflight` 或 `cli` 里写第二套正则解析。
- 写入值用 `format_env_value` 双引号包裹并转义 `\`、`"`、`$`、换行，防止 dotenv 把密钥里的 `$xxx` 当成变量二次展开。
- 密钥生成后循环自检 `weak_secret_reason`（排除 `change-me` 占位、常见默认口令、弱词片段；Nacos token 额外验证
  合法 Base64 且解码 ≥32 字节；Mongo 密码限制 URL-safe 字符）。
- `compose.yaml` 密码统一 `${VAR:-}` 而非 `${VAR:?}`，确保缺 `.env` 时 `down`/`ps`/`config` 仍可用；
  必填拦截放在预检里，所需密钥集合 = 服务原始配置引用的 `${VAR}` ∩ `spec.toml` `[secrets]` 键。

## 测试策略

- 规则全是吃普通 `dict` / 字符串的纯函数，单测直接传 dict 断言结果，**不需要也不许写内存 Fake 容器/Compose**。
- 解析 compose 输出的测试用 `tests/fixtures/compose_services.json`（真实 `docker compose config --format json`
  导出的切片），不要把 `mem_limit` 或 `depends_on` 改写成自己臆想的结构。
- 端到端行为交给 `./scripts/smoke.sh` 和 CI 的真实 Docker：冒烟脚本复制文件到临时目录并把顶层项目名改成
  `dev-infra-smoke`，避免碰到开发者本机正在跑的 `dev-infra` 容器和数据卷；结束用 trap 兜底清理容器与卷。
