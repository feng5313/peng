#!/bin/bash
# peng_backups 备份分支定期清理策略（事务#3748，plan21 P1-A）
#
# 背景：peng 框架 tool_backup.py 为每个修改文件的事务自动创建
# peng_backups/task#N 镜像分支（BACKUP_BRANCH_PREFIX="peng_backups/task#"），
# 但框架本身无清理机制，导致分支堆积（本仓库曾达 151 个）。
#
# 本脚本由 cron 每日调用：删除 tip 提交早于 RETENTION_DAYS 的备份分支，
# 防止再次堆积。活跃事务持续产生新快照、刷新分支 tip，不会被误删；
# 已删除分支的 commit 仍可在 git gc grace 期内按 hash 回滚（回滚机制
# 直接引用 commit hash，非分支引用）。
#
# 安全约束：
# - 仅处理 peng_backups/task#* 前缀分支，绝不触碰其他分支
# - 仅删除 tip 提交早于 RETENTION_DAYS 天的分支（活跃分支 tip 持续刷新）
# - 跳过排除清单 EXCLUDE_FILE 中的分支（持有唯一有价值内容的分支）
# - 跳过被任何 worktree 检出的分支
# - 所有删除动作记入 LOG
#
# 扩展：如需清理其他仓库，复制本脚本并修改 REPO，或在 cron 中多行调用。

REPO="/mnt/p/feng/work/huizi"
RETENTION_DAYS=7
EXCLUDE_FILE="/mnt/p/feng/work/peng/data/backup_cleanup_exclude.txt"
LOG="/mnt/p/feng/work/peng/logs/backup_cleanup.log"

cd "$REPO" 2>/dev/null || exit 0

cutoff=$(date -d "$RETENTION_DAYS days ago" +%s)

# 被 worktree 检出的分支清单（绝不删除）
checked_out=$(git worktree list --porcelain 2>/dev/null |
    awk '/^branch refs\/heads\//{sub("^branch refs/heads/","");print}')

deleted=0
while IFS= read -r branch; do
    # 排除清单（每行一个完整分支名，# 开头为注释）
    if [ -f "$EXCLUDE_FILE" ] &&
        grep -v '^[[:space:]]*#' "$EXCLUDE_FILE" 2>/dev/null | grep -qxF "$branch"; then
        continue
    fi
    # worktree 检出保护
    if printf '%s\n' "$checked_out" | grep -qxF "$branch"; then
        continue
    fi
    # tip 提交年龄
    tip_ts=$(git log -1 --format=%ct "$branch" 2>/dev/null)
    [ -z "$tip_ts" ] && continue
    if [ "$tip_ts" -lt "$cutoff" ]; then
        if git branch -D "$branch" >/dev/null 2>&1; then
            deleted=$((deleted + 1))
            echo "$(date '+%F %T') deleted old backup branch: $branch" >>"$LOG"
        fi
    fi
done < <(git branch --format='%(refname:short)' | grep '^peng_backups/task#')

if [ "$deleted" -gt 0 ]; then
    echo "$(date '+%F %T') cleanup done: deleted $deleted branch(es)" >>"$LOG"
fi
exit 0