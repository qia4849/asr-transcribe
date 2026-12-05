#!/usr/bin/env bash
# 从远端/网络盘增量同步录音到本地目录（可选步骤）。
#
# 只在一种情况下需要它：Docker 无法 bind mount 网络驱动器
# （典型是 Docker Desktop，把网络盘挂进容器会得到空目录且不报错）。
# 原生 Linux Docker 可以直接把 IN_DIR_HOST 指向挂载点，不需要本脚本。
#
# 用法：
#   SRC=/mnt/recordings bash scripts/sync-in.sh
#   然后 .env 里把 IN_DIR_HOST 指到 DST（默认取 .env 的 IN_DIR_HOST）
set -euo pipefail

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$PROJECT/docker/.env"

envval() {
    [ -f "$ENV_FILE" ] && grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"' || true
}

# SRC 是源（网络盘/远端挂载点），必须自己指定——没有通用默认值
SRC="${SRC:-${REMOTE_SRC:-}}"
if [ -z "$SRC" ]; then
    echo "错误: 请用 SRC= 指定源目录，例如 SRC=/mnt/recordings bash scripts/sync-in.sh" >&2
    exit 1
fi

# DST 是本地落地目录，默认取 .env 里的 IN_DIR_HOST（相对 docker/ 解析）
DST="${DST:-$(envval IN_DIR_HOST)}"
DST="${DST:-$PROJECT/data/in}"
case "$DST" in
    /*) ;;
    *) DST="$PROJECT/docker/$DST" ;;
esac
DST="$(realpath -m "$DST" 2>/dev/null || printf '%s' "$DST")"

DAYS="${DAYS:-2}"
MIN_AGE_SEC="${MIN_AGE_SEC:-60}"
DATE="${DATE:-}"
LOG="${LOG:-$PROJECT/work/sync.log}"

mkdir -p "$(dirname "$LOG")" "$DST"
log() { echo "[$(date '+%F %T')] $*" >>"$LOG"; }

if [ ! -d "$SRC" ]; then
    log "错误: 源目录不存在 $SRC（挂载点是否就绪？）"
    echo "错误: 源目录不存在 $SRC" >&2
    exit 1
fi

echo "源   $SRC"
echo "落地 $DST"

# 只同步修改时间超过 MIN_AGE_SEC 的文件，避免把正在写入的半截录音搬过来。
# find -mmin 以分钟为单位，向上取整，最少 1 分钟。
MIN_MIN=$(( (MIN_AGE_SEC + 59) / 60 ))
[ "$MIN_MIN" -lt 1 ] && MIN_MIN=1

if [ -n "$DATE" ]; then
    day_list="$DATE"
else
    day_list=$(for i in $(seq 0 $((DAYS - 1))); do date -d "-$i day" +%Y%m%d; done)
fi

copied=0
skipped=0
failed=0

for d in $day_list; do
    src_day="$SRC/$d"
    [ -d "$src_day" ] || continue
    dst_day="$DST/$d"
    mkdir -p "$dst_day"

    while IFS= read -r -d '' f; do
        rel="${f#"$src_day"/}"
        out="$dst_day/$rel"
        if [ -f "$out" ]; then
            skipped=$((skipped + 1))
            continue
        fi
        mkdir -p "$(dirname "$out")"
        if cp -p "$f" "$out" 2>/dev/null; then
            copied=$((copied + 1))
        else
            failed=$((failed + 1))
            log "复制失败: $f"
        fi
    done < <(find "$src_day" -type f -name '*.wav' -mmin "+$MIN_MIN" -print0 2>/dev/null)
done

if [ "$copied" -gt 0 ] || [ "$failed" -gt 0 ]; then
    log "同步完成: 新增 $copied, 已存在 $skipped, 失败 $failed"
fi
