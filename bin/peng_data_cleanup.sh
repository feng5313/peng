#!/bin/bash
# peng data 备份目录定期清理策略（事务#4374）
#
# 背景：tool_backup.py 为每个事务在 data/ 下生成备份数据，框架本身无清理
# 机制，导致长期堆积（file_backups 曾达 639G、history 125G、rollback_ids 2.3G）。
#
# 清理对象（按事务 id 关联）：
#   data/file_backups/task#N/          外部文件 git 备份仓库
#   data/history/task#N/               迭代 history/checklist 备份
#   data/rollback_ids/task-N/          回滚 meta 目录
#   data/rollback_ids/task-N.json      回滚序号文件
#   data/external_manifests/task-N.json 外部文件 manifest
#
# 删除规则（🔧 事务#4374 升级）：
# - running 事务：永不删除
# - 已归档事务（根消息 archived_at 非空）：立即删除
# - DB 中不存在的事务（已彻底删除）：立即删除
# - 其余（未归档的 completed/cancelled/failed）：completed_at 早于
#   RETENTION_DAYS → 删除；completed_at 为空用目录 mtime 兜底
# - psql 查询失败：直接退出，绝不删除（安全兜底）
#
# 由 cron 每日调用（与 peng_backup_cleanup.sh 同模式）。

DATA_DIR="/mnt/p/feng/work/peng/data"
RETENTION_DAYS=7
LOG="/mnt/p/feng/work/peng/logs/data_cleanup.log"
TASKS_TMP=$(mktemp /tmp/peng_data_cleanup_tasks.XXXXXX)
trap 'rm -f "$TASKS_TMP"' EXIT

# 拉取事务清单（id|status|completed_at|archived）；失败则退出
# archived：根消息 archived_at 非空（事务#4374：归档事务备份立即清理）
PGPASSWORD=peng_password psql -h localhost -U peng -d peng_db \
    -t -A -F'|' -c "select t.id,t.status,t.completed_at,(m.archived_at is not null)::int from tasks t left join messages m on t.message_id=m.id;" \
    >"$TASKS_TMP" 2>/dev/null
if [ $? -ne 0 ]; then
    echo "$(date '+%F %T') ERROR: psql 查询失败，跳过本次清理" >>"$LOG"
    exit 1
fi

cutoff=$(date -d "$RETENTION_DAYS days ago" +%s)

declare -A TSTATUS TCOMPLETED TARCHIVED
while IFS='|' read -r tid status cat arch; do
    [ -n "$tid" ] && { TSTATUS[$tid]=$status; TCOMPLETED[$tid]=$cat; TARCHIVED[$tid]=$arch; }
done <"$TASKS_TMP"

# 判断事务 tid 的备份是否可删（参数2=用于 mtime 兜底的目录/文件）
# 🔧 事务#4374：DB 不存在（事务已彻底删除）→ 立即删；已归档 → 立即删；
# running → 永不删；其余按 RETENTION_DAYS 保留期
should_delete() {
    local tid=$1 ref=$2
    if [ -z "${TSTATUS[$tid]+x}" ]; then
        return 0  # DB 不存在：事务已删除，备份无回滚价值
    fi
    case "${TSTATUS[$tid]}" in
        running) return 1 ;;
    esac
    if [ "${TARCHIVED[$tid]}" = "1" ]; then
        return 0  # 已归档：立即清理
    fi
    local ts=""
    if [ -n "${TCOMPLETED[$tid]}" ]; then
        ts=$(date -d "${TCOMPLETED[$tid]}" +%s 2>/dev/null)
    fi
    [ -z "$ts" ] && ts=$(stat -c %Y "$ref" 2>/dev/null)
    [ -n "$ts" ] && [ "$ts" -lt "$cutoff" ] && return 0
    return 1
}

deleted=0
freed_kb=0

# 删除目录（先取大小记日志）
del_dir() {
    local dir=$1 label=$2
    local kb=$(du -sk "$dir" 2>/dev/null | cut -f1)
    if rm -rf "$dir" 2>/dev/null; then
        deleted=$((deleted + 1))
        freed_kb=$((freed_kb + ${kb:-0}))
        echo "$(date '+%F %T') deleted $label: $dir (${kb:-?}KB)" >>"$LOG"
    fi
}

# 1) file_backups/task#N
for d in "$DATA_DIR"/file_backups/task#*; do
    [ -d "$d" ] || continue
    tid=${d##*task#}
    should_delete "$tid" "$d" && del_dir "$d" "file_backups"
done

# 2) history/task#N
for d in "$DATA_DIR"/history/task#*; do
    [ -d "$d" ] || continue
    tid=${d##*task#}
    should_delete "$tid" "$d" && del_dir "$d" "history"
done

# 3) rollback_ids/task-N 目录 + task-N.json
for d in "$DATA_DIR"/rollback_ids/task-*; do
    [ -e "$d" ] || continue
    tid=${d##*task-}
    tid=${tid%%.json}
    if [ -d "$d" ]; then
        should_delete "$tid" "$d" && del_dir "$d" "rollback_ids"
    elif [ -f "$d" ]; then
        if should_delete "$tid" "$d"; then
            rm -f "$d" && deleted=$((deleted + 1)) && \
                echo "$(date '+%F %T') deleted rollback_ids: $d" >>"$LOG"
        fi
    fi
done

# 4) external_manifests/task-N.json
for f in "$DATA_DIR"/external_manifests/task-*.json; do
    [ -f "$f" ] || continue
    tid=${f##*task-}
    tid=${tid%.json}
    if should_delete "$tid" "$f"; then
        rm -f "$f" && deleted=$((deleted + 1)) && \
            echo "$(date '+%F %T') deleted external_manifests: $f" >>"$LOG"
    fi
done

if [ "$deleted" -gt 0 ]; then
    echo "$(date '+%F %T') cleanup done: deleted $deleted item(s), freed ~$((freed_kb / 1024))MB" >>"$LOG"
fi
exit 0
