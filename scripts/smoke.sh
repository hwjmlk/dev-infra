#!/usr/bin/env bash
# 真实 Docker 冒烟脚本：在隔离临时目录（独立项目名）中验证 init → up → exec → down，不影响本机已有栈。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/dev-infra-smoke.XXXXXX")"

cleanup() {
  if [ -f "$WORK/.env" ]; then
    (cd "$WORK" && ./dev down >/dev/null 2>&1 || true)
  fi
  # 兜底按冒烟专用项目名清理卷与网络
  docker compose -p dev-infra-smoke -f "$WORK/compose.yaml" --project-directory "$WORK" \
    --profile '*' down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$WORK/devinfra"
cp "$REPO_ROOT/dev" "$REPO_ROOT/compose.yaml" "$REPO_ROOT/spec.toml" "$WORK/"
cp "$REPO_ROOT/devinfra/"*.py "$WORK/devinfra/"
# 使用独立项目名，绝不触碰本机 dev-infra 真实容器与卷
sed -i.bak 's/^name: dev-infra$/name: dev-infra-smoke/' "$WORK/compose.yaml" && rm -f "$WORK/compose.yaml.bak"

# 挑选一个空闲高端口避开宿主 6379
FREE_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"

cd "$WORK"
./dev init
./dev init --example

# 负向验证：.env 权限 0644 必须被预检拦截，且报错原因确实是权限问题（防止其它原因造成“假通过”）
chmod 644 "$WORK/.env"
if ./dev up redis --dry-run 2>"$WORK/perm_err.log" >/dev/null; then
  echo "❌ .env 权限过宽未被拦截"
  exit 1
fi
grep -q "权限" "$WORK/perm_err.log" || { cat "$WORK/perm_err.log"; exit 1; }
rm -f "$WORK/perm_err.log"
chmod 600 "$WORK/.env"
./dev doctor

echo "REDIS_PORT=$FREE_PORT" >> .env

echo "==> 启动 redis（端口 $FREE_PORT）"
./dev up redis --wait-timeout 180
./dev ps

echo "==> exec 透传与退出码"
./dev exec redis -- sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ping | grep -q PONG'
if ./dev exec redis -- sh -c 'exit 42'; then
  echo "❌ exec 非零退出码未透传"
  exit 1
else
  rc=$?
  [ "$rc" -eq 42 ] || { echo "❌ 期望退出码 42，实际 $rc"; exit 1; }
fi

./dev logs redis --tail 5 >/dev/null
./dev down redis

echo "✅ 冒烟测试全部通过"
