#!/usr/bin/env bash
# 上线前自检：确认宿主机路径、容器可见性、写入权限都没问题。
#
# 为什么必须查容器可见性：Docker Desktop 把网络盘 bind mount 进容器时，
# 会得到一个空目录而且不报错。不查这一项，容器会一直「无待处理任务」，
# 看起来像卡住了，实际是压根看不到文件。
set -uo pipefail

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$PROJECT/docker/.env}"
IMAGE="${IMAGE:-asr-transcribe:local}"
COMPOSE_FILE="$PROJECT/docker/docker-compose.yml"

fail=0
ok()   { echo "  [OK]   $*"; }
warn() { echo "  [警告] $*"; }
err()  { echo "  [失败] $*"; fail=1; }

# .env 里的相对路径以 docker/ 目录为基准，与 compose 的解析规则一致
resolve() {
    local p="$1"
    case "$p" in
        /*) ;;
        *) p="$PROJECT/docker/$p" ;;
    esac
    realpath -m "$p" 2>/dev/null || printf '%s' "$p"
}

echo "== 1. 读取配置 =="
if [ ! -f "$ENV_FILE" ]; then
    err "找不到 $ENV_FILE（先 cp docker/.env.example docker/.env）"
    exit 1
fi
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
SRC="$(resolve "${IN_DIR_HOST:-../data/in}")"
DST="$(resolve "${OUT_DIR_HOST:-../data/out}")"
WORKD="$(resolve "${WORK_HOST:-../data/work}")"
MODELD="$(resolve "${MODELS_HOST:-../models}")"
EVID="$(resolve "${EVIDENCE_DIR_HOST:-../data/evidence}")"
echo "  输入 $SRC"
echo "  输出 $DST"
echo "  工作 $WORKD"
echo "  模型 $MODELD"
echo "  证据 $EVID"

echo
echo "== 2. 输入目录 =="
if [ -d "$SRC" ]; then
    ok "$SRC 存在"
    dates=$(ls -1 "$SRC" 2>/dev/null | grep -cE '^[0-9]{8}$' || true)
    echo "       日期目录 $dates 个"
    latest=$(ls -1 "$SRC" 2>/dev/null | grep -E '^[0-9]{8}$' | sort | tail -1 || true)
    if [ -n "$latest" ]; then
        echo "       最新批次 $latest"
        n=$(find "$SRC/$latest" -name '*.wav' 2>/dev/null | wc -l | tr -d ' ')
        echo "       该批次 wav $n 个"
        [ "$n" -gt 0 ] || warn "最新批次里没有 wav，确认录音机是否在写入"
    else
        warn "没有任何 <YYYYMMDD> 日期目录。结构应为 <输入>/<日期>/<编号>/*.wav"
    fi
    if ls "$SRC" >/dev/null 2>&1; then ok "可读"; else err "不可读，检查挂载和权限"; fi
else
    err "$SRC 不存在，先执行 bash scripts/init-dirs.sh"
fi

echo
echo "== 3. 输出目录 =="
if [ -d "$DST" ]; then
    ok "$DST 存在"
else
    warn "$DST 不存在，尝试创建"
    mkdir -p "$DST" 2>/dev/null && ok "已创建" || err "创建失败，先手动 mkdir -p $DST"
fi
# 宿主机当前用户不可写不算致命：容器以 root 运行，写入走的是容器身份。
# 但如果想自己直接管理输出文件，还是 chown 给当前用户更方便。
if [ -d "$DST" ] && touch "$DST/.preflight" 2>/dev/null; then
    rm -f "$DST/.preflight"
    ok "当前用户可写"
else
    warn "当前用户 $(id -un) 不可写（容器以 root 运行，不影响产出；想手动管理就 sudo chown $(id -un):$(id -un) $DST）"
fi

echo
echo "== 3b. 工作区 / 模型 / 证据目录 =="
for pair in "工作区:$WORKD" "模型:$MODELD" "证据:$EVID"; do
    label="${pair%%:*}"; dir="${pair#*:}"
    if [ -d "$dir" ]; then
        ok "$label $dir"
    else
        warn "$label $dir 不存在，启动时 Docker 会自动创建（属主 root）"
    fi
done
if [ -d "$MODELD" ] && [ -z "$(ls -A "$MODELD" 2>/dev/null)" ]; then
    warn "模型目录是空的，首次启动会联网下载约 2GB；离线环境请先手工放置模型"
fi

echo
echo "== 4. Docker 与镜像 =="
if ! command -v docker >/dev/null 2>&1; then
    err "找不到 docker 命令"
    echo
    echo "自检未通过，先解决上面的问题。"
    exit 1
fi
ok "docker 可用"
if docker image inspect "$IMAGE" >/dev/null 2>&1; then
    size=$(docker image inspect "$IMAGE" --format '{{.Size}}' 2>/dev/null | awk '{printf "%.2fGB", $1/1024/1024/1024}')
    ok "镜像 $IMAGE 已存在（$size）"
else
    err "镜像 $IMAGE 不存在，先构建：docker compose -f $COMPOSE_FILE build"
fi

echo
echo "== 5. 容器可见性（关键项）=="
if docker image inspect "$IMAGE" >/dev/null 2>&1 && [ -d "$SRC" ]; then
    host_n=$(ls -1 "$SRC" 2>/dev/null | wc -l | tr -d ' ')
    ctr_n=$(docker run --rm -v "$SRC":/data/in:ro --entrypoint sh "$IMAGE" \
        -c 'ls -1 /data/in 2>/dev/null | wc -l' 2>/dev/null | tr -d '[:space:]')
    ctr_n="${ctr_n:-0}"
    echo "       宿主机可见 $host_n 项 / 容器内可见 $ctr_n 项"
    if [ "$ctr_n" -gt 0 ]; then
        ok "容器能读到输入目录，可以直接跑"
    else
        err "容器看不到 $SRC 的内容"
        echo "       最常见的原因：Docker Desktop（Windows/macOS）不支持 bind mount 网络驱动器，"
        echo "       或者宿主机路径在容器视角下不是同一个位置。两条路："
        echo "       a) 用原生 Linux Docker，网络盘可直接挂载"
        echo "       b) 用 scripts/sync-in.sh 先把文件同步到本地，再把 IN_DIR_HOST 指到落地目录"
    fi
    if docker run --rm -v "$DST":/data/out --entrypoint sh "$IMAGE" \
        -c 'touch /data/out/.preflight 2>/dev/null && rm -f /data/out/.preflight' 2>/dev/null; then
        ok "容器可写输出目录"
    else
        err "容器无法写入 $DST"
    fi
else
    warn "跳过（镜像或输入目录不可用）"
fi

echo
if [ "$fail" -eq 0 ]; then
    echo "自检通过，可以启动：docker compose -f $COMPOSE_FILE up -d"
else
    echo "自检未通过，先解决上面标 [失败] 的项。"
fi
exit "$fail"
