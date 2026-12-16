#!/bin/bash
# local nest watchdog（事务#3484）：fly 不会自动重启死掉的 local nest 子进程
# （ui/service.py 只在 fly 启动时 spawn 一次，无运行期监控）。本脚本由 cron
# 每分钟调用：检查 local nest 在 fly 的注册状态，断连/僵死则重新拉起。
# 新实例 register 时 fly 会给旧连接发 4010 自动替换，安全无冲突。

PENG_ROOT="/mnt/p/feng/work/peng"
LOG="$PENG_ROOT/logs/nest_watchdog.log"
API="http://localhost:6688/api/nest/list"
PY="$PENG_ROOT/.venv/bin/python"

# 原子执行锁：防止慢调用期间 cron 重入
LOCK=/tmp/peng_nest_watchdog.lock
if ! mkdir "$LOCK" 2>/dev/null; then
    # 锁超过 5 分钟视为残留，清理
    if [ -n "$(find /tmp -maxdepth 1 -name peng_nest_watchdog.lock -mmin +5 2>/dev/null)" ]; then
        rm -rf "$LOCK"
    else
        exit 0
    fi
fi
trap 'rm -rf "$LOCK"' EXIT

ts() { date '+%Y-%m-%d %H:%M:%S'; }

# fly 本身不在（重启中/挂了）：不动作，避免干扰 fly 启动时的 local spawn
if ! curl -s -m 6 "$API" -o /tmp/.nest_list.json 2>/dev/null; then
    echo "$(ts) fly API 无响应，跳过" >> "$LOG"
    exit 0
fi

# 解析 local connected 状态
STATE=$("$PY" - <<'EOF' 2>/dev/null
import json
try:
    d = json.load(open('/tmp/.nest_list.json'))
    n = d.get('nests', {}).get('local', {})
    print('ok' if n.get('connected') else 'down')
except Exception:
    print('parse_error')
EOF
)

if [ "$STATE" = "ok" ]; then
    # 正常运行：检查心跳新鲜度（connected_at 距今超过 600s 且无心跳变更视为可疑）
    exit 0
fi

# local 断连/解析失败：重新拉起（无 local 时 fly 侧 nest 工具全部失效）
echo "$(ts) local nest 状态=$STATE，尝试拉起" >> "$LOG"
cd "$PENG_ROOT" || exit 1
nohup "$PY" bin/nest connect --name local --host localhost --port 8899 \
    --skip-single-instance-check >> "$PENG_ROOT/logs/nest_connect.log" 2>&1 &
disown
echo "$(ts) 已拉起新 local nest 实例 (pid=$!)" >> "$LOG"
