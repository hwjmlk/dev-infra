# dev-infra 实现笔记（维护者向）

记录 CLI 内部约定与踩坑原因；面向使用者的说明见 `README.md`，中间件兼容注意见 `docs/pitfalls.md`。

- **`${VAR:-默认}` 端口字符串不能用 `rsplit(":", 2)` 裸切**：`:-` 本身含冒号，
  对 `${BIND_ADDR:-127.0.0.1}:${MYSQL_PORT:-3306}:3306` 直接 `rsplit(":", 2)` 会从
  `MYSQL_PORT:-3306` 中间切开。正确做法：先用正则 `^(?:[^:]*):\$\{([A-Za-z_][A-Za-z0-9_]*):-(\d+)\}:(\d+)$`
  整串匹配（见 `domain/models.py` 的 `_PORT_MAP_RE`），或先匹配完整 `${...}` token。
- **只读 `config` 与副作用命令的降级策略必须分开**：`.env` 中 `BIND_ADDR=localhost` 时，
  `docker compose config` 与 `exec` 都会报 `invalid IP address: localhost`（Compose 在执行前解析完整 service）。
  只允许只读 `config` 用 `SAFE_HOST_OVERRIDES` 重读以输出体检报告；**`exec`/`restart`/`up` 等绝不自动重试**，
  否则非幂等 `exec` 会在第一次返回非零退出码后被重复执行。
- **`timeout=None` 必须在适配器原样传递**：`logs -f`、交互式 `exec -it` 和 `./dev compose` 透传若被
  `timeout or 120` 兜底成 120s，会在两分钟后被静默杀死。适配器将普通命令默认超时与显式 `None` 严格区分。
- **容器配置哈希存在但标签可能缺失**：`docker compose config --hash '*'` 与容器标签
  `com.docker.compose.config-hash` 一致（可用 `diff` 精确判定 `in_sync`）；但外部脚本手工启动的容器
  可能没有该标签（如本机 `mall-*` 容器 `labels={}`），`diff` 对此类容器回退端口对比并标 `unknown`。

- **绝不能拿 `mysqladmin ping` 验证密码对错**：MySQL 的 `mysqladmin ping` 设计为存活探针——即使返回
  `Access denied`（错误密码）也退出码为 `0`（stdout 为空），只有服务挂掉才非零。改为
  `docker exec -e MYSQL_PWD=... mysql -uroot -h127.0.0.1 --batch --skip-column-names -e "SELECT 1"`：
  退出码 0 为 `True`；`ERROR 1045` / `Access denied` 为 `False`；`no such container` / `is not running` /
  `Can't connect to MySQL server` 等不可达情况为 `None`（未知，不误报凭据不一致）。

- **`flock` 同进程二次加锁会自锁失败**：`flock` 锁与 open file description 绑定，对同一 `.dev-infra.lock`
  另开 fd 再次 `LOCK_EX | LOCK_NB`（哪怕前一个锁也是本进程持有的）会返回 `EWOULDBLOCK`。所有变更在
  外层 `_transaction` / `rotate_secret` / `doctor --fix-ports` 获取排他锁后，内部只能直接调用
  `ctx.compose.execute(...)`，绝不能再调用会进入 `ctx.lock.lock(...)` 的公共 `lifecycle.up` 或
  `rotate_secret` 自身；只读 doctor 与 dry-run 使用共享锁。
- **测试重写 `_exec` 拦截不到真实 `execute`**：真实变更执行走 `SubprocessCompose._run_streamed`（`Popen`
  流式双流读取，不走只读 `config` 用的 `subprocess.run` `_exec`），测试若只覆写 `_exec` 会真的执行
  `docker compose`；测试应覆写 `_run_streamed` 注入脚本，或使用 `dry_run=True`。
- **只 `proc.kill()` 杀 Shell 会让超时等待被孤儿孙进程拖满**：`sh -c "...; sleep 5"` 或 Compose 派生子进程
  在 Shell 被杀后仍持有 stdout/stderr 写端，reader 线程收不到 EOF，随后主线程关闭 pipe 会被缓冲锁阻塞数秒。
  `Popen` 使用 `start_new_session=True`，超时时用 `os.killpg(..., SIGKILL)` 杀整个进程组，再 `join` 并关闭管道。
- **派生端口必须同时注入 `config` 与 `up` 环境**：若只在 `up` 时注入 `NACOS_GRPC_PORT` 派生值，而 `config --hash`
  或 `config --format json` 没注入，Compose 会用 compose.yaml 默认 9848 计算插值与 hash，导致「算出来的配置」和
  「启动出来的容器」不一致（`diff` 假漂移）。在 `_build_env` 统一注入 `_derived_env()`（并给 `_raw_port_vars`
  的 `--no-interpolate` 调用传 `include_derived=False` 防递归）。
- **Compose `stop_grace_period` 在 JSON 中是纳秒整数**：`docker compose config --format json` 输出
  `stop_grace_period: 30000000000`（30s），直接 `int()` 当秒会变成 300 亿秒。`_duration_seconds` 对 ≥1e6 的
  数值按纳秒换算，并兼容 `"30s"`/`"1m"`/`"500ms"` 字符串，默认 20s。
- **`init --force --rotate-secrets` 与 `rotate-secret` 语义不同**：前者只重写 `.env` 密钥文本（数据卷内 MySQL
  密码不变），后者才是在线改库 + 改文件 + 重建同步容器内 `MYSQL_ROOT_PASSWORD`（compose mysql healthcheck 用
  `MYSQL_PWD="$$MYSQL_ROOT_PASSWORD"` 读的是**容器内环境变量**，只改 `.env` 而不重建容器会让健康检查继续用旧密码）。
- **端口自动派生必须对齐 `${VAR:-default}` 的非空语义**：若进程环境变量是空串 `""`，Compose `:-` 会视为未设并
  回落 `.env` 或默认值；派生逻辑同样用「进程环境非空值 > `.env` 非空值」判断目标端口变量是否已显式设置，空串仍派生。
- **`stop_grace_period` 字符串需按单位换算**：`_duration_seconds` 支持 `ms` / `s` / `m` / `h` 后缀并向下取整到秒，
  最小 1 秒；不要只识别 `s`/`m`，否则 `"2h"` 会误按 20 秒处理。
- **轮换失败的回滚边界**：`rotate_secret` 必须先在本地算出 `build_up_plan`（纯计算，失败时库和 `.env` 都还没动），
  再执行 SQL 改密；只有库内密码真正改过（`db_changed=True`）后才把「库内改回」压入 LIFO 撤销栈。
  SQL 阶段失败直接抛 `rotation_sql_failed`，不做任何回滚，避免把“没改过”的库误当“改过”再操作一次。
- **`requires` 只约束 Result 型分片**：`MODEL` / `SETTINGS` / `CONTAINERS` / `RUNTIME` 失败时，依赖它们的规则跳过；
  `NETWORK` / `CREDENTIALS` 是尽力采集的快照，不因采集失败阻断规则评估。
- **`--no-interpolate` 原始配置读取需单飞**：`_raw_config` 用双检锁保证同轮调用 `model()` 与 `settings()` 时只起一次
  `docker compose config --no-interpolate` 子进程。
- **顺序观测而非 Future 依赖图**：`collect_observation` 按分片依赖顺序同步采集，不再用线程池 + Future 闭包编排；
  本机 Compose 子进程耗时短，顺序实现更快也更易排查（仅 `lsof` 不可用时的 socket 端口兜底保留并发）。
  每轮采集仍通过 `Result[T]` 显式传递 MODEL/SETTINGS/CONTAINERS/RUNTIME 的失败，避免吞成空值。
- **透传命令与全局输出选项互斥**：`logs` / `exec` / `compose` 的 `CommandSpec(passthrough=True)`，`main` 在参数
  校验后直接拒绝 `--output` / `--json`（`UsageError`，退出码 2），避免把 JSON 包装混进子进程原始输出。
- **`.env` 与 `.env.example` 写入均原子替换**：`adapters/env_store.py::_write_atomic` 用同目录 `mkstemp` + `fchmod` +
  `os.replace`，`.env` 权限 0600、`.env.example` 0644，失败时清理临时文件。
- **`doctor` 的聚合结果归 app 层**：`DoctorOutcome.summary` / `has_fail` / `to_data()` 统一计算 pass/warn/fail/info/total
  与 JSON 结构，CLI 层只负责渲染，不再自行统计。
- **Docker 不可用不得伪装成「全部未创建」**：`RuntimeProbePort.containers(project)` 不接受 `strict` 参数，
  `docker ps` 非零或 `PermissionError`/`OSError` 一律转成 `DaemonError`（退出码 4）；`ps`/`urls`/`diff` 等查询
  命令必须让错误冒泡，不能捕获后返回空容器列表导致误报 `absent`。
- **容器内密钥只通过环境传递**：`exec_in_container` 的 argv 只写 `-e KEY`（不带值），真实值放进
  `subprocess.run(env=...)`，避免密码出现在进程参数与 `ps` 输出中。
- **`argparse` 失败也必须遵守输出契约**：`CliArgumentParser.error` 抛 `ArgParseError`，`main` 在解析前
  预扫描 `--json` / `--output json`：JSON 模式输出 `usage_error` Envelope，其余向 stderr 打印中文用法错误，
  退出码均为 2；`help <未知主题>` 同样走 `UsageError`，不得泄漏 traceback。
- **`--auto-fix-ports` 的副作用边界**：`--dry-run` 只计算并展示将修正的端口变量，绝不写 `.env`；真实执行时
  先保存 `.env` 原文，后续重建计划、预检或前置守卫失败都要把 `.env` 原子恢复。缺少 `.env` 时
  `apply_port_fixes` 直接报 `dotenv_missing`，不创建只含端口变量的残缺 `.env`。
- **只读体检也要锁**：`doctor` 默认用共享锁（`shared=True`）采集快照，避免与变更事务交错产生撕裂结果；
  `doctor --fix-ports` 用排他锁，把写回 `.env` 与体检放在同一临界区。
- **后置验证不把 `starting` 当成功**：`verify_containers_healthy` 同时拒绝 `unhealthy` 与 `starting`，
  并复用事务内已取得的 `SettingsSnapshot` 做日志脱敏与端点解析。
- **轮换必须在触碰数据库前完成预检**：`rotate_secret` 在旧密码鉴权后先 `build_up_plan` 并跑
  `PolicyRequest(PREFLIGHT)`（过滤 `secret.strength`，因为轮换目的就是替换弱密码），其余阻断项直接失败，
  此时 SQL 与 `.env` 均未改动；SQL 字面量用会话级 `NO_BACKSLASH_ESCAPES` + 单引号双写，不依赖服务端默认
  `sql_mode`。轮换器按服务注册在 `ROTATORS`，新增服务只需实现 `CredentialRotator`。
- **端口变量匹配必须精确到服务**：`ComposeModel.port_var_for(service, container_port)` 只做精确匹配，
  不能因容器端口号相同就跨服务借用变量名。
- **`spec.toml` 完整性校验**：`kind="uri"` 的 endpoint 必须声明非空 `scheme`；`credential_var` 必须属于该服务
  `required_secrets`；策略规则 `spec.required_secrets` 会比对 compose 实际引用的变量与服务声明的
  `required_secrets`，遗漏即 FAIL。
- **配置指纹纳入 `spec.toml`**：`files_fingerprint` 覆盖 `compose.yaml`、`spec.toml` 与 `.env`，任一在预检后
  变化都会在前置守卫中止执行。
- **脱敏按密钥长度降序替换**：`redact_secrets` 先替换更长的密钥，避免短密钥先命中破坏长密钥匹配；
  不再跳过长度 <4 的密钥。
- **模块拆分约定**：策略引擎（`domain/policy.py`）、规则实现与自带中文案（`domain/policy_rules.py`，
  以 `check_*` 导出供引擎注册）、类型（`domain/policy_types.py`）分离，不再维护全局文案注册表；
  Finding 自带完整 `title`/`message`/`fix`，`to_dict()` 即对外 JSON 契约。Compose 适配器拆为只读配置读取
  （`adapters/compose_config.py`）与 `SubprocessCompose`（`adapters/compose_cli.py`，承载计划执行与
  `_run_streamed`）；CLI 命令表由 `cli/table.py` 声明，命令函数直接消费 `argparse.Namespace`，
  不设 Options 中间层。
- **禁止匿名卷的判定口径**：`ServiceModel` 从 `docker compose config` 解析 `mount_targets`
  （命名卷 / bind / tmpfs 的容器目标路径）与 `anonymous_volumes`（短语法 `- /path` 或长语法缺 `source`）；
  `Slice.VOLUMES` 通过 `docker image inspect --format '{{json .Config.Volumes}}'` 批量读取镜像声明的
  `VOLUME`（未 pull 的镜像从结果中省略，避免误报）。策略规则 `_check_volumes` 在 `doctor` 与 `up` /
  `restart --recreate` 预检中：compose 显式匿名挂载、镜像 `VOLUME` 未被 `mount_targets` 覆盖 → FAIL；
  运行中容器 `docker inspect .Mounts` 出现 64 位十六进制卷名（匿名卷）→ WARN。新增服务或升级镜像若引入
  新 `VOLUME`，`./dev up` 会在启动前失败，需在 `compose.yaml` 补命名卷或 `tmpfs`。
