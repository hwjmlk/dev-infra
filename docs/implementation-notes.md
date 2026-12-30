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
  `docker.mysql_auth_status` 用 `docker exec -i -e MYSQL_PWD <容器> mysql ... -e "SELECT 1"`，密码只经环境变量
  传递（`-e MYSQL_PWD` 只写变量名，明文不进 argv 与宿主机 `ps`）。返回三态枚举 `MysqlAuthStatus`：
  成功 `OK`、`ERROR 1045`/`Access denied` 判 `WRONG_PASSWORD`、容器未运行/不可达判 `UNREACHABLE`（不误报密码不一致）。

## compose.yaml / compose config 数据细节

- **端口字符串不能 `rsplit(":", 2)`**：`${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306` 里的 `:-` 本身带冒号。
  用正则 `(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*):-\d+\}:(\d+)` 直接匹配 `端口变量` 与 `容器端口` 段；`(?<!\$)` 负向后行用于
  跳过 `$${VAR}` 这种 Compose 转义字面量（同理 `_VAR_REF_RE` 与 `envfile._DEFAULT_REF_RE` 也要加）。
- **预检硬前置失败必须短路，不带着空数据继续跑下游规则**：Compose 插件不可用、版本低于 2.24.0、daemon 不可达、
  `compose config` 解析失败时，`_load_check_snapshot` 直接返回该根因 FAIL（`check_startup` / `check_doctor` 共用）。否则 `defaults={}` / `values={}`
  会让下游连锁报出“.env 存在未识别变量”“密钥缺失”等假问题，掩盖真正原因。缺 Compose 时提示文案走 `docker.compose_missing_hint()`。
- **密钥脱敏集中在 CLI 输出边界**：`cli._print_issues` 与 `main` 的 `DevError`/`UsageError` 处理统一用 `_known_secret_values()`
  收集 `.env` 与进程环境的密钥并调 `docker.redact`，这样任何分支的报错文案都不会漏脱敏；注意 `passthrough()` 是原样流式输出，不走这条边界。
- **`config --format json` 的数字字段常是字符串**：`mem_limit` 形如 `"1073741824"`，`published` 是 `"13306"`。
  用 `int(...)` 转换（并处理缺省/非数字区间串），不要假设是 int 直接比较。
- **镜像 `VOLUME` 覆盖必须同时算 `tmpfs`**：compose 的 `tmpfs:` 在 JSON 中是服务顶层独立字段，不在 `volumes` 数组里。
  之前只查 `volumes[].target` 把 Kafka `/etc/kafka/secrets` 误报成未覆盖。`docker.image_volumes` 只 inspect 本地
  已拉取的镜像（inspect 失败返回空），绝不在预检时顺手触发镜像 `pull`。多个服务统一走
  `docker.image_volumes_batch`（一次 `docker image inspect` 拿全部镜像，任一未拉取时回退逐个），避免逐服务起子进程。
- **识别本项目占用端口走结构化 inspect，不回读展示文案**：`docker.published_ports()` 用 `docker container inspect`
  读取 `NetworkSettings.Ports` 与 compose 项目标签，返回 `PublishedPort(port, bind_ip, name, project)`，由
  `external_docker_owners` / `project_owned_ports` 两个纯函数分别生成外部占用描述和本项目端口归属，统一为
  `PortUsage(port, bind_ip, description)`（NamedTuple，兼容三元组解包）。项目标签与 `project_name()` 必须完全相等，否则前缀相同的冒烟项目
  会被误判为本项目而跳过外部端口冲突；绑定 IP 也要参与 `bind_ips_overlap` 判断，通配地址与具体 IP 重叠、不同具体 IP 不重叠。
- **预检密钥取值走服务 environment 结构化 JSON，不拆 `config --environment` 文本行**：`config --environment` 对多行值输出
  未加引号的物理换行，按行 `partition("=")` 会截断值或伪造新键。`service_secret_values` 用 `--no-interpolate` 原始串定位
  “源密钥变量名 -> 服务 environment 键”的纯引用关系，再从 `compose config` JSON 的 `environment` 取值并做可逆的 `$$` -> `$`
  还原（支持 `MONGO_INITDB_ROOT_PASSWORD` 这类与源变量名不同的容器键，以及换行/美元符号密码），供密钥强度检查与
  `mysql_auth_status` 共用；仅当密钥未被纯引用映射时才回退 `.env`/进程环境原值。`docker.compose_env()` 只留给 `./dev env`
  展示（密钥只显示 `********`，非密钥多行值转义换行）。`./dev env` 用到的 `config --environment` 自 Compose 2.24.0 提供，故最低版本卡 2.24.0。
- **不要给子进程注入派生端口环境变量**：以前把 `NACOS_GRPC_PORT = NACOS_PORT + 1000` 注入 `docker compose`
  子进程 env，一旦 `config` 与 `up` 某处注入不一致，Compose 算出的 `config-hash` 就会假漂移。现在派生逻辑已删，
  `nacos_port_offset_issue` 直接读 `nacos.ports` 的实际 `published` 端口并在不满足 +1000 偏移时 WARN，容器重建交给 Compose 原生 config-hash。
- **项目名由命令行 `-p` 硬锁定，不依赖 `COMPOSE_PROJECT_NAME` 约束**：`compose_base()` 固定带 `-p project_name()`，
  `run()` / `passthrough()` 的子进程环境统一经 `_subprocess_env()` 剥离 `COMPOSE_PROJECT_NAME`。`_cmd_compose` 除显式带 `-p` 外，
  还会拒绝用户参数里的 `-p`/`--project-name`、`-f`/`--file`、`--project-directory`（含 `-pfoo` 与 `--opt=val` 形式）——因为 Compose
  全局参数后者覆盖前者，若不拦截，后置 `-p` 就能让 `./dev compose` 跨到别的项目执行 `down -v`。
  Compose 中 `-p` 优先级高于环境变量与 `.env` 里的 `COMPOSE_PROJECT_NAME`，因此 `check_hosts` 对该变量只给 WARN 提醒删除。
  `project_name()` 只认 `compose.yaml` 顶层 `name:`，读不到文件或缺 `name:` 直接抛 `DevError`，绝不静默回落猜测项目名。
- **运行中容器与端口状态查询失败必须 fail-closed**：`docker.project_containers()` / `published_ports()` 遇到 `docker ps`
  非零退出码直接抛 `DevError`，绝不返回空列表冒充“没有运行中的容器”。`_guard_running_deps` 因此中止 `stop`/`rm`；
  `check_startup` / `check_doctor` 捕获容器状态读取失败时输出单条根因 FAIL 并短路后续依赖活跃状态的检查，端口映射读取失败只跳过端口检查、保留内存检查。
- **“活跃容器”统一用 `preflight.ACTIVE_STATES`（`running`/`restarting`/`paused`）**：只认 `state == "running"` 会漏掉
  正在重启或已暂停但仍占端口/内存的容器，导致槽位冲突、反向依赖保护和 doctor 端口检查误判放行。`_cmd_restart` 不带目标
  时也用它筛出要重启的服务（原生 `docker compose restart` 不带参数会把已停掉的 core 服务重新拉起）。
- 端口冲突判断除查 `published_ports` 外，还结合 `lsof -Fpcn` 的绑定 IP（`external_busy_ports` 对 Docker 映射和 `lsof` 监听统一按
  `bind_ips_overlap` 过滤），并对目标绑定地址做 TCP 连接探测（`port_connectable(port, host)`）兜底 lsof 因权限漏报进程的情况；
  候选连接探测集合在 `_port_stage` 算好作为纯参数传入，同时 `taken` 排除集包含所有目标服务的期望端口，避免建议端口撞同批兄弟服务。

## `.env` 写入与密钥

- 写 `.env` 一律走 `envfile.write_atomic`（同目录 `mkstemp` → `fchmod 0600` → 写完后 `os.replace`，fd 所有权与临时文件清理由
  `write_atomic` 内部严格收口）；`write_atomic` 本身**不清理** `docker._config_cache`（写 `.env.example` 不影响插值缓存），
  只有真正改写了 `.env` 的 `init_env` 在写完后显式调用 `clear_config_cache()`。`.env.example` 权限为 `0644`。
- `compose_var_defaults()` 的默认值只来自 `--no-interpolate` 字符串里的 `${VAR:-default}`，**禁止在 Python 里再硬编码
  `BIND_ADDR`/`INFRA_HOST`/`ROCKETMQ_HOST` 等 `setdefault` 兜底**——否则从 compose.yaml 删掉变量后它仍会被 Python“复活”进模板。
  未知变量白名单 = `defaults ∪ _referenced_vars(raw) ∪ spec.secrets ∪ {COMPOSE_PROJECT_NAME}`（覆盖无默认值 `${VAR}` 的引用）。
- 弱口令提示文案**不回显密钥原值**；`docker.redact` 只替换长度 ≥ 8 的密钥值，避免 1～3 位短弱口令把错误文本里的端口/行号全局替换打花。
- **`.env` 文本解析全仓库只保留 `envfile.parse_dotenv_line` / `parse_dotenv` 一处实现**：必须处理 `KEY="val" # 注释`
  （先找闭合引号再确认其后只有空白或 `#` 注释），否则引号残留进值会让 `BIND_ADDR` 等校验误报；双引号内的
  `\"`、`\$`、`\\`、`\n`、`\t`、`\r` 转义要与 `docker compose config --environment` 语义一致（可用带转义的值
  与 `format_env_value` 做往返测试）。不要再去 `preflight` 或 `cli` 里写第二套正则解析。
- 写入值用 `format_env_value` 双引号包裹并转义 `\`、`"`、`$`、换行，防止 dotenv 把密钥里的 `$xxx` 当成变量二次展开。
- 密钥生成后循环自检 `weak_secret_reason`（排除 `change-me` 占位、常见默认口令、弱词片段；Nacos token 额外验证
  合法 Base64 且解码 ≥32 字节；Mongo 密码限制 URL-safe 字符）。
- `init_env` 判断“是否占位符需要重新生成”只用 `is_placeholder_secret`（精确匹配 `spec.example_value` 或 `change-me` 前缀等），
  不要退回 `"changeme" in low` 子串匹配——否则用户自设密码恰好含该子串会被 `--force` 悄悄轮换。`weak_secret_reason` 里的
  `WEAK_WORDS` 词典是 doctor 给用户的弱口令提醒，与 `init_env` 是否改写文件是两件事。密钥去重对“保留未改动的密钥”同样生效。
- `compose.yaml` 密码统一 `${VAR:-}` 而非 `${VAR:?}`，确保缺 `.env` 时 `down`/`ps`/`config` 仍可用；
  必填拦截放在预检里，所需密钥集合 = 服务原始配置引用的 `${VAR}` ∩ `spec.toml` `[secrets]` 键。

## Shell 与 macOS Bash 3.2 兼容

- macOS 自带 `/bin/bash` 是 **3.2**，即使设了 UTF-8 locale，双引号字符串里 `$VAR` 后紧跟中文全角字符（如 `）`）也会把全角字符的
  字节并入变量名，在 `set -u` 下直接报 `unbound variable`。shell 脚本里凡是后面可能跟非 ASCII 字符的变量一律写 `${VAR}`。
- **EXIT trap 不能只靠 `$?` 透传失败码**：实测 Bash 3.2 在 `set -euo pipefail` 下因 `set -u` 展开错误退出并进入 EXIT trap 时，
  trap 里的 `$?` 已经是 `0`，会造成“中途崩掉却返回 0”的假绿。正确写法：脚本开头 `done_ok=0`，trap 内若 `done_ok != 1` 强制
  `rc=1`，只有全部断言跑完才置 `done_ok=1`。
- 冒烟脚本涉及挂载 `config/...` 的服务（如 caddy/nginx），复制仓库到临时目录时必须 `cp -R config`，不能假设只挂 `.env`。

## 测试策略

- 规则全是吃普通 `dict` / 字符串的纯函数，单测直接传 dict 断言结果，**不需要也不许写内存 Fake 容器/Compose**。
- 解析 compose 输出的测试用 `tests/fixtures/compose_services.json`：由 `scripts/update_compose_fixture.py`
  在独立临时目录复制 `compose.yaml` 与 `config/` 后，以最小环境白名单执行 `docker compose config`
  （不继承任何密钥/端口变量；compose.yaml 密钥引用均带 `${VAR:-}` 默认值，无需假密钥兜底）。
  只投影测试与预检用到的 `image/ports/depends_on/mem_limit/profiles/tmpfs/volumes`（不导出 `environment`，
  从结构上杜绝密钥进入 fixture），bind `source` 归一化为 `<ROOT>/...`；`--check`（`mise run fixture-check`）直接校验同步，
  单测只断言 fixture 字段契约，不额外加载生成器私有函数做重复测试。
- 端到端行为交给 `./scripts/smoke.sh`（`mise run smoke`）和 CI 的真实 Docker：冒烟脚本复制文件到临时目录并把顶层项目名改为
  `dev-infra-smoke-<随机 8 位 hex>`（另一对照项目加 `-other` 后缀），支持多终端并发且不影响本机正在跑的 `dev-infra`；
  清理调用显式 `env -u COMPOSE_PROJECT_NAME docker compose ...`；结束用 trap 兜底清理容器与卷，并保留 `done_ok` 防 Bash 3.2 假绿。
- 本地与 CI 共用 `mise.toml` `[tasks]`（`mise run check` 汇总除冒烟外的全部门禁）。工具版本不在仓库锁死：
  shell/markdown 工具由 CI 执行 `mise use -g <tool>@latest`；`ruff`/`basedpyright` 用 `UV_EXCLUDE_NEWER='7 days'` + `uvx`
  并显式 `--default-index https://pypi.org/simple`（本机阿里云 PyPI 镜像 simple 缺上传时间，会让 exclude-newer 过滤全部版本）。
  Python 测试与脚本任务直接调 `python3`，避免 `uv run` 在无 `[project]` 的本仓库自动生成 `.venv` 与 `uv.lock`。
