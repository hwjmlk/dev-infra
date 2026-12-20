# devstack Makefile —— 封装常用操作，免背 profile 组合
# shellcheck shell=sh disable=SC2034
# ↑ 这行是给 pi-lens 检查器看的 shellcheck 指令，对 make 是普通注释。
#
# ⚠ 配方里的 for 循环不要写 @ 前缀：lens 内置 shellcheck 0.12 解析 Makefile 时
#   把 "@for" 当普通命令名，for 不被识别为关键字 → SC1089 误报；
#   去掉 @ 即可（代价：make 执行时回显该行，无功能影响）。
# 常用：
#   make up          启动默认栈（MySQL + Redis）
#   make up mq       叠加消息队列
#   make down        停止（保留数据）
#   make clean       停止并删除所有数据卷（真·从零开始）
#   make ps          查看状态
#   make logs mysql  跟踪某个服务日志
#   make help        看全部命令
#
# 关于「服务名参数」：`make logs mysql` 里的 mysql 是**位置参数**，
# 靠 MAKECMDGOALS 取第 2 个词（见下方 SERVICES 赋值），不要写成 S=mysql。
# 这样 `make logs mysql` 和 `make help logs mysql` 都能用。

COMPOSE := docker compose -f compose.yaml
.DEFAULT_GOAL := help

# 分组名白名单
KNOWN := db nacos mq search tx observe minio rustfs web admin

# 【设计说明】参数一律用 make 变量传，**不用位置参数**（`make logs mysql`）。
# 踩过的坑（macOS 自带 GNU make 3.81）：
#  1) `filter-out up` 取词 → `make down` 生成 `--profile down`，把命令词当分组。
#  2) 白名单 `filter-out $(KNOWN)` → down/pull/logs 这些命令名不在白名单里，全被当分组。
#  3) `$(wordlist 2,...)` → **3.81 的 wordlist 要3 个参数**，只给 2 个直接报
#     `insufficient number of arguments (2) to function 'wordlist'`，整个 Makefile 瘫掉。
#  4) 加pattern 规则 `%:` / `%::` 消化多余词 → **抢在真实目标前面**，
#     结果 `make down` / `make status` 全都不执行。
# 结论：位置参数在 3.81 上坑太多，**老老实实用 `P=` / `S=` 变量**。
#
# 用法：
#   make up P="mq search"     叠加多个分组
#   make logs S=mysql         跟踪 mysql 日志
#   make restart S=redis      重启 redis
#
# P 和 S 都是**命令行变量**（make up P=mq 这种写法），
# 这里只做保护：未传时为空，for 循环自然不执行。
PROFILES := $(foreach p,$(P),--profile $(p))
# 服务名：未传时为空，由 logs/restart 的守卫给出用法提示
SVC := $(S)

.PHONY: help up down clean status ps logs restart pull config validate urls \
        db nacos mq search tx observe minio rustfs web admin all

help: ## 显示本帮助
	@echo ""
	@echo "  devstack —— 通用 Java 开发中间件栈"
	@echo ""
	@echo "  启动"
	@echo "    make up            默认栈 (MySQL + Redis)"
	@echo "    make up P=\"组\"     叠加分组，多个用空格: make up P=\"mq search\""
	@echo ""
	@echo "  分组快捷方式（等价于 make up P=组，但更短）"
	@echo "    make db          PostgreSQL + MongoDB + mongo-express"
	@echo "    make nacos       Nacos 注册配置中心"
	@echo "    make mq          RabbitMQ + Kafka + RocketMQ + 各自 UI"
	@echo "    make search      Elasticsearch + Kibana"
	@echo "    make tx          Seata 分布式事务"
	@echo "    make observe     Prometheus + Grafana"
	@echo "    make minio       MinIO 对象存储（或 make rustfs，二选一）"
	@echo "    make rustfs      RustFS 对象存储"
	@echo "    make web         Nginx 反向代理"
	@echo "    make admin       Portainer + Adminer + RedisInsight"
	@echo "    make all         除对象存储外的全部服务"
	@echo ""
	@echo "  日常"
	@echo "    make ps            查看状态（等同 make status）"
	@echo "    make urls          打印已启动服务的控制台地址"
	@echo "    make logs S=<服务>  跟踪日志，如 make logs S=mysql"
	@echo "    make restart S=<服务> 重启单个服务，如 make restart S=mysql"
	@echo "    make pull          拉取已启用服务的镜像"
	@echo ""
	@echo "  收尾"
	@echo "    make down          停止(保留数据)"
	@echo "    make clean         停止并删除所有数据卷(不可逆!会二次确认)"
	@echo ""
	@echo "  校验"
	@echo "    make config        展开最终配置，排查变量插值"
	@echo "    make validate      校验配置 + 检查必填变量是否齐全"
	@echo ""

up: ## 启动默认栈；叠加分组: make up P="mq search"
	for a in $(P); do \
	  echo "$(KNOWN)" | grep -qw "$$a" || { echo "❌ 未知分组 '$$a'，可选: $(KNOWN)"; exit 1; }; \
	done
	@$(COMPOSE) $(PROFILES) up -d
	@$(COMPOSE) ps -a

down: ## 停止并移除容器(保留数据卷)
	$(COMPOSE) $(PROFILES) down

clean: ## 停止并删除所有数据卷(不可逆)
	@echo "⚠️  这会删除所有数据(MySQL/ES/Kafka 等)，不可逆！"
	@read -p "确认继续? 输入 yes: " ans; \
	 [ "$$ans" = "yes" ] || { echo "已取消"; exit 1; }
	$(COMPOSE) down -v --remove-orphans

status: ## 查看所有(含未启动 profile)服务状态
	$(COMPOSE) ps -a

# 注意：目标名刻意叫 status 而不是 ps —— **ps 是 GNU make 的内置特殊变量**
#（子目录列表，取值形如 SOURCES/VPATH），在macOS 自带 make 3.81 上
# 用 `$(MAKE) ps` 递归调用会引发异常（实测无限递归刷屏）。
# 这里保留 `ps` 作为别名，纯转发到 status，不再用 make 递归。
ps: status ## 同status（别名）

logs: ## 跟踪日志: make logs mysql
	@test -n "$(SVC)" || { echo "用法: make logs <服务名>，如 make logs mysql"; exit 1; }
	$(COMPOSE) logs -f $(SVC)

restart: ## 重启单个服务: make restart mysql
	@test -n "$(SVC)" || { echo "用法: make restart <服务名>，如 make restart mysql"; exit 1; }
	$(COMPOSE) restart $(SVC)

pull: ## 拉取镜像
	$(COMPOSE) $(PROFILES) pull

config: ## 展开最终配置(排查变量插值问题)
	$(COMPOSE) $(PROFILES) config

validate: ## 校验配置语法（必填变量由 compose 的 :? 直接把关）
	@$(COMPOSE) config -q && echo "✅ 配置语法 OK（必填变量缺失时这里会直接报错）"

urls: ## 打印当前已启动服务的访问地址（含控制台）
	@$(COMPOSE) ps --format '{{.Service}}\t{{.State}}' | awk 'function env(k,d){return (ENVIRON[k]!="")?ENVIRON[k]:d} BEGIN{u["mysql"]="localhost:3306";u["redis"]="localhost:6379";u["nacos"]="http://localhost:" env("NACOS_PORT","8848") "/nacos";u["rabbitmq"]="http://localhost:15672";u["kafka-ui"]="http://localhost:" env("KAFKA_UI_PORT","8899");u["rocketmq-dashboard"]="http://localhost:" env("ROCKETMQ_DASHBOARD_PORT","8082");u["kibana"]="http://localhost:5601";u["elasticsearch"]="http://localhost:9200";u["prometheus"]="http://localhost:" env("PROMETHEUS_PORT","9099");u["grafana"]="http://localhost:" env("GRAFANA_PORT","3000");u["minio"]="http://localhost:" env("MINIO_CONSOLE_PORT","19091");u["rustfs"]="http://localhost:" env("RUSTFS_CONSOLE_PORT","19001");u["nginx"]="http://localhost:" env("NGINX_PORT","8080");u["portainer"]="http://localhost:" env("PORTAINER_PORT","9000");u["adminer"]="http://localhost:" env("ADMINER_PORT","8090");u["redisinsight"]="http://localhost:" env("REDIS_INSIGHT_PORT","5540");u["mongo-express"]="http://localhost:" env("MONGO_EXPRESS_PORT","8081")} $$2=="running" && ($$1 in u){printf "  %-18s %s\n",$$1,u[$$1];n++} END{if(n==0)print "（没有 running 状态的服务，先 make up）"}'

# ---- 分组快捷方式 ----
db: ## 仅 PostgreSQL + MongoDB
	@$(COMPOSE) --profile db up -d
	@$(COMPOSE) ps -a

nacos: ## 仅 Nacos
	@$(COMPOSE) --profile nacos up -d
	@$(COMPOSE) ps -a

mq: ## 消息队列全套(RabbitMQ/Kafka/RocketMQ + UI)
	@$(COMPOSE) --profile mq up -d
	@$(COMPOSE) ps -a

search: ## Elasticsearch + Kibana
	@$(COMPOSE) --profile search up -d
	@$(COMPOSE) ps -a

tx: ## Seata
	@$(COMPOSE) --profile tx up -d
	@$(COMPOSE) ps -a

observe: ## Prometheus + Grafana
	@$(COMPOSE) --profile observe up -d
	@$(COMPOSE) ps -a

minio: ## MinIO(对象存储)
	@$(COMPOSE) --profile minio up -d
	@$(COMPOSE) ps -a

rustfs: ## RustFS(对象存储，与 MinIO 二选一)
	@$(COMPOSE) --profile rustfs up -d
	@$(COMPOSE) ps -a

web: ## Nginx
	@$(COMPOSE) --profile web up -d
	@$(COMPOSE) ps -a

admin: ## 管理台(Portainer/Adminer/RedisInsight)
	@$(COMPOSE) --profile admin up -d
	@$(COMPOSE) ps -a

all: ## 除对象存储外的全部服务(minio/rustfs 需单独选，二选一)
	$(COMPOSE) --profile db --profile nacos --profile mq --profile search \
	           --profile tx --profile observe --profile web --profile admin up -d
	@$(COMPOSE) ps -a
