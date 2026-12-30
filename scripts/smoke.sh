#!/usr/bin/env bash
# 真实 Docker 冒烟测试：全程在临时目录与随机独立项目名（dev-infra-smoke-<id>）中执行，
# 即使多个终端/任务并发运行也不会互相清理容器或数据卷，不触碰本机其它栈。
# 覆盖：init/权限拦截、doctor、redis 启动与 exec 退出码、caddy 启动与 nginx 互斥拦截、
#       COMPOSE_PROJECT_NAME 跨项目隔离保护、compose 覆盖参数拦截、mongo-express 依赖拉起与反向依赖保护。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/dev-infra-smoke.XXXXXX")"
RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4().hex[:8])')"
PROJECT="dev-infra-smoke-${RUN_ID}"
OTHER_PROJECT="${PROJECT}-other"
# Bash 3.2（macOS 自带）在 set -u 展开失败进入 EXIT trap 时会把 $? 变成 0；
# 因此只有全部断言真正执行完（done_ok=1）才允许以 0 退出，杜绝“异常中断却返回 0”的假绿。
done_ok=0

cleanup() {
  if [ -f "${WORK}/compose.yaml" ]; then
    env -u COMPOSE_PROJECT_NAME docker compose -p "${PROJECT}" -f "${WORK}/compose.yaml" \
      --project-directory "${WORK}" --profile '*' down -v --remove-orphans >/dev/null 2>&1 || true
    env -u COMPOSE_PROJECT_NAME docker compose -p "${OTHER_PROJECT}" -f "${WORK}/compose.yaml" \
      --project-directory "${WORK}" --profile '*' down -v --remove-orphans >/dev/null 2>&1 || true
  fi
  rm -rf "${WORK}" || true
}
trap 'rc=$?; if [ "${done_ok}" -ne 1 ]; then rc=1; fi; cleanup; exit "${rc}"' EXIT

free_port() {
  python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()'
}

P_REDIS="$(free_port)"
P_CADDY="$(free_port)"
P_MONGO="$(free_port)"
P_MONGO_EXPRESS="$(free_port)"

mkdir -p "${WORK}/devinfra" "${WORK}/other/devinfra"
cp "${REPO_ROOT}/dev" "${REPO_ROOT}/compose.yaml" "${REPO_ROOT}/spec.toml" "${WORK}/"
cp "${REPO_ROOT}/devinfra/"*.py "${WORK}/devinfra/"
cp -R "${REPO_ROOT}/config" "${WORK}/config"
# 第二个隔离项目副本，用于验证环境变量/.env 中的 COMPOSE_PROJECT_NAME 不会串改本项目
cp "${REPO_ROOT}/dev" "${REPO_ROOT}/compose.yaml" "${REPO_ROOT}/spec.toml" "${WORK}/other/"
cp "${REPO_ROOT}/devinfra/"*.py "${WORK}/other/devinfra/"

sed -i.bak "s/^name: dev-infra$/name: ${PROJECT}/" "${WORK}/compose.yaml" && rm -f "${WORK}/compose.yaml.bak"
sed -i.bak "s/^name: dev-infra$/name: ${OTHER_PROJECT}/" "${WORK}/other/compose.yaml" && rm -f "${WORK}/other/compose.yaml.bak"

cd "${WORK}"
./dev init
./dev init --example
{
  echo "REDIS_PORT=${P_REDIS}"
  echo "CADDY_PORT=${P_CADDY}"
  echo "MONGO_PORT=${P_MONGO}"
  echo "MONGO_EXPRESS_PORT=${P_MONGO_EXPRESS}"
} >> .env

# 负向验证：.env 权限 0644 必须被预检拦截，且原因确实是权限问题
chmod 644 .env
if ./dev up redis --dry-run 2>perm_err.log >/dev/null; then
  echo "❌ .env 权限过宽未被拦截"
  exit 1
fi
grep -q "权限" perm_err.log || { cat perm_err.log; exit 1; }
rm -f perm_err.log
chmod 600 .env
./dev doctor

echo "==> 启动 redis（端口 ${P_REDIS}）"
./dev up redis --wait-timeout 180
./dev ps
./dev exec redis -- sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ping | grep -q PONG'
rc=0
./dev exec redis -- sh -c 'exit 42' || rc=$?
[ "${rc}" -eq 42 ] || { echo "❌ exec 期望退出码 42，实际 ${rc}"; exit 1; }
./dev logs redis --tail 5 >/dev/null

echo "==> 启动 caddy（端口 ${P_CADDY}）并验证 nginx 互斥槽位"
./dev up caddy --wait-timeout 180
# 不用 curl | grep -q：grep -q 提前退出会在 pipefail 下让 curl 因 SIGPIPE 误报失败
caddy_page="$(curl -fsS "http://127.0.0.1:${P_CADDY}/")"
grep -q "dev-infra caddy" <<< "${caddy_page}"
./dev exec caddy -- caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
if ./dev up nginx --dry-run >caddy_mutex.log 2>&1; then
  echo "❌ caddy 运行时启动 nginx 未被互斥槽位拦截"
  cat caddy_mutex.log
  exit 1
fi
grep -q "互斥" caddy_mutex.log || { cat caddy_mutex.log; exit 1; }
rm -f caddy_mutex.log

echo "==> 验证 COMPOSE_PROJECT_NAME 不会跨项目执行 down，且缺密码时不刷变量未设置警告"
printf 'COMPOSE_PROJECT_NAME=%s\n' "${PROJECT}" > "${WORK}/other/.env"
chmod 600 "${WORK}/other/.env"
(cd "${WORK}/other" && COMPOSE_PROJECT_NAME="${PROJECT}" ./dev down) >other_down.log 2>&1
if grep -q "variable is not set" other_down.log; then
  cat other_down.log
  exit 1
fi
rm -f other_down.log
n_alive="$(docker ps --filter "label=com.docker.compose.project=${PROJECT}" --format '{{.Names}}' \
  | grep -cE "^${PROJECT}-(redis|caddy)-" || true)"
[ "${n_alive}" -eq 2 ] || { echo "❌ COMPOSE_PROJECT_NAME 环境覆盖影响到了其它项目容器"; exit 1; }

if ./dev compose -- -p "${OTHER_PROJECT}" ps >compose_override.log 2>&1; then
  echo "❌ ./dev compose 后置 -p 覆盖未被拒绝"
  exit 1
fi
grep -q "禁止传入" compose_override.log || { cat compose_override.log; exit 1; }
rm -f compose_override.log

echo "==> 启动 mongo-express（自动带起 mongodb）并验证反向依赖保护"
./dev up mongo-express --wait-timeout 240
if ./dev down mongodb >mongo_dep.log 2>&1; then
  echo "❌ 反向依赖保护未拦截 down mongodb"
  exit 1
fi
grep -q "依赖" mongo_dep.log || { cat mongo_dep.log; exit 1; }
rm -f mongo_dep.log
./dev exec mongo-express -- node -e 'console.log("exec ok")'
rc=0
./dev exec mongo-express -- node -e 'process.exit(42)' || rc=$?
[ "${rc}" -eq 42 ] || { echo "❌ mongo-express exec 期望退出码 42，实际 ${rc}"; exit 1; }

./dev down mongo-express
./dev down mongodb
./dev down

done_ok=1
echo "✅ 冒烟测试全部通过"
