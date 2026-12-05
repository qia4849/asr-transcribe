#!/usr/bin/env bash
# 按 docker/.env 里的配置，把运行需要的宿主机目录都建好，并打印一份清单。
#
# 用法：
#   bash scripts/init-dirs.sh          # 建目录
#   bash scripts/init-dirs.sh --check  # 只检查不创建
#
# 幂等：已存在的目录不动，也不会清空任何内容。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$ROOT/docker/.env"
ENV_EXAMPLE="$ROOT/docker/.env.example"
CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

if [ -f "$ENV_FILE" ]; then
    SRC="$ENV_FILE"
    SRC_DESC="docker/.env"
else
    SRC="$ENV_EXAMPLE"
    SRC_DESC="docker/.env.example（还没建 .env，用示例默认值）"
fi

echo "配置来源: $SRC_DESC"
echo

# 取变量值；未定义时用第二个参数兜底
getv() {
    local key="$1" fallback="$2" v
    v="$(grep -E "^${key}=" "$SRC" 2>/dev/null | tail -1 | cut -d= -f2- || true)"
    [ -n "$v" ] && printf '%s' "$v" || printf '%s' "$fallback"
}

# 相对路径以 docker/ 目录为基准，与 docker compose 的解析规则一致
resolve() {
    local p="$1"
    case "$p" in
        /*) ;;
        *) p="$ROOT/docker/$p" ;;
    esac
    realpath -m "$p" 2>/dev/null || printf '%s' "$p"
}

# 变量名 | 兜底值 | 用途说明 | 是否必须有内容
ENTRIES=(
    "IN_DIR_HOST|../data/in|录音输入根目录（只读挂载）|no"
    "OUT_DIR_HOST|../data/out|转写结果输出根目录|yes"
    "WORK_HOST|../data/work|任务库 tasks.db 所在目录|yes"
    "MODELS_HOST|../models|模型缓存目录（空目录会自动下载）|yes"
    "EVIDENCE_DIR_HOST|../data/evidence|失败证据（只存文本日志）|yes"
)

missing=0
for entry in "${ENTRIES[@]}"; do
    IFS='|' read -r key fallback desc need <<< "$entry"
    raw="$(getv "$key" "$fallback")"
    path="$(resolve "$raw")"

    if [ -d "$path" ]; then
        status="已存在"
    elif [ "$CHECK_ONLY" = "1" ]; then
        status="缺失"
        missing=$((missing + 1))
    else
        mkdir -p "$path" 2>/dev/null && status="已创建" || { status="创建失败（权限？）"; missing=$((missing + 1)); }
    fi

    printf '  %-20s %-30s %s\n' "$key" "$raw" "$status"
    printf '  %-20s → %s\n' "" "$path"
    printf '  %-20s %s\n\n' "" "$desc"

    # 输入目录为空时给个提示，避免以为没生效
    if [ "$key" = "IN_DIR_HOST" ] && [ -d "$path" ] && [ -z "$(ls -A "$path" 2>/dev/null)" ]; then
        printf '  %-20s ⚠ 输入目录是空的。自测时把 wav 按 <日期>/<编号>/ 放进来，\n' ""
        printf '  %-20s   例如 %s/20260101/000/20260101120000000--13800138000-Out-000.wav\n\n' "" "$path"
    fi
done

if [ "$CHECK_ONLY" = "1" ] && [ "$missing" -gt 0 ]; then
    echo "有 $missing 个目录缺失，去掉 --check 再跑一次即可创建。"
    exit 1
fi

echo "完成。下一步：docker compose -f docker/docker-compose.yml up -d"
