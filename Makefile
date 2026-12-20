# dev-infra Makefile —— 封装常用操作，免背 profile 组合
# shellcheck shell=sh disable=SC2034
#
# 配方里的 for 循环不写 @ 前缀：避免 shellcheck 解析 Makefile 时报 SC1089 误报。
# 常用：
#   make up          启动默认栈（MySQL + Redis）
#   make up mq       叠加消息队列
#   make down        停止（保留数据）
#   make clean       停止并删除所有数据卷（真·从零开始）
#   make ps          查看状态
#   make logs mysql  跟踪某个服务日志
#   make help        看全部命令

COMPOSE := docker compose -f compose.yaml
.DEFAULT_GOAL := help

# 分组名白名单
KNOWN := db nacos mq search tx observe minio rustfs web admin

# 参数一律用命令行变量 P（分组）/ S（服务名）传，不用位置参数：
# 在 GNU make 3.81 上位置参数与 filter-out/wordlist/pattern 规则组合坑多，实测放弃。
PROFILES := $(foreach p,$(P),--profile $(p))
# 服务名：未传时为空，由 logs/restart 的守卫给出用法提示
SVC := $(S)

.PHONY: help up down clean status ps logs restart pull config validate urls \
        db nacos mq search tx observe minio rustfs web admin all

help: ## 显示本帮助
	@echo ""
	@echo "  dev-infra —— 通用 Java 开发中间件栈"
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

# 目标名用 status：ps 是 GNU make 内置特殊变量，`$(MAKE) ps` 递归调用会异常；ps 仅作别名。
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

validate: ## 校验配置语法 + 弱密码检测
	@$(COMPOSE) config -q && echo "✅ 配置语法 OK（必填变量缺失时这里会直接报错）"
	# 弱密码检测（不能用 if/then 多行写法：shellcheck 解析 Makefile recipe 时会误报 SC1089）
	@! grep -qE '^(MYSQL_ROOT_PASSWORD|POSTGRES_PASSWORD|REDIS_PASSWORD|MONGO_ROOT_PASSWORD|GRAFANA_ADMIN_PASSWORD|MINIO_ROOT_PASSWORD|RUSTFS_ROOT_PASSWORD|NACOS_AUTH_TOKEN)=(123456|change-me|admin|password)' .env || { echo "❌ .env 存在弱密码/模板默认值，请改成强随机串（openssl rand -hex 12）"; exit 1; }
	@echo "✅ 无弱密码"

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
