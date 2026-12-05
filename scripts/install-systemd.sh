#!/usr/bin/env bash
# 安装 systemd 托管。
#
#   MODE=direct  容器直接读网络盘挂载点（原生 Docker），只装常驻 worker
#   MODE=sync    先同步落地到本地再转写（Docker Desktop 等挂不了网络盘的情况）
#
#   WITH_RESTART=1  额外装一个每天定时重启容器的 timer（默认开）
#   RESTART_AT=05:00 重启时刻，24 小时制 HH:MM
#
# 用法： bash scripts/install-systemd.sh
#        MODE=sync DST=/asr-in bash scripts/install-systemd.sh
#        RESTART_AT=04:30 bash scripts/install-systemd.sh
#        WITH_RESTART=0 bash scripts/install-systemd.sh      # 不要定时重启
set -euo pipefail

PROJECT="${PROJECT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
UNIT_SRC="$PROJECT/systemd"
UNIT_DST="/etc/systemd/system"
ENV_FILE="$PROJECT/docker/.env"
COMPOSE_FILE="$PROJECT/docker/docker-compose.yml"
MODE="${MODE:-direct}"
RUN_USER="${RUN_USER:-$(id -un)}"
DAYS="${DAYS:-2}"
MIN_AGE_SEC="${MIN_AGE_SEC:-60}"
DST="${DST:-/asr-in}"
WITH_RESTART="${WITH_RESTART:-1}"
RESTART_AT="${RESTART_AT:-05:00}"

die() { echo "错误: $*" >&2; exit 1; }

[ -d /run/systemd/system ] || die "systemd 未运行。
若在 WSL 里，先在 /etc/wsl.conf 加入：
[boot]
systemd=true
然后 Windows 执行 wsl --shutdown，重新进入后重试。
原生 Linux 请确认 systemctl 可用。"

command -v docker >/dev/null 2>&1 || die "找不到 docker 命令"
[ -d "$UNIT_SRC" ] || die "找不到 $UNIT_SRC"
[ -f "$ENV_FILE" ] || die "找不到 $ENV_FILE，先复制 .env.example 为 .env"

SRC="$(grep -E '^IN_DIR_HOST=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"' || true)"
case "$SRC" in
    /*) ;;
    *)  [ -n "$SRC" ] && SRC="$(realpath -m "$PROJECT/docker/$SRC" 2>/dev/null || printf '%s' "$PROJECT/docker/$SRC")" ;;
esac
[ -n "$SRC" ] || die "docker/.env 里 IN_DIR_HOST 为空"

# ---- 定时重启相关的取值 ----
DOCKER_BIN="$(command -v docker || echo /usr/bin/docker)"

# 容器名从 compose 里取，取不到用默认名。改名时只改 compose 就够，这里自动跟随。
CONTAINER="${CONTAINER:-$(grep -E '^[[:space:]]*container_name:' "$COMPOSE_FILE" 2>/dev/null \
    | head -1 | sed 's/.*container_name:[[:space:]]*//' | tr -d '"' || true)}"
CONTAINER="${CONTAINER:-asr-transcribe}"

# 校验并规范化时刻：允许 5:00，统一成 05:00
normalize_time() {
    local t="$1" h m
    if [[ "$t" =~ ^([0-9]{1,2}):([0-9]{2})$ ]]; then
        h=$((10#${BASH_REMATCH[1]}))
        m=$((10#${BASH_REMATCH[2]}))
        if [ "$h" -le 23 ] && [ "$m" -le 59 ]; then
            printf '%02d:%02d' "$h" "$m"
            return 0
        fi
    fi
    die "RESTART_AT 格式应为 HH:MM（24 小时制，00:00 ~ 23:59），收到: $t"
}
[ "$WITH_RESTART" = "1" ] && RESTART_AT="$(normalize_time "$RESTART_AT")"

echo "==> 项目目录 $PROJECT"
echo "==> 输入目录 $SRC"
echo "==> 模式     $MODE"
if [ "$WITH_RESTART" = "1" ]; then
    echo "==> 定时重启 每天 $RESTART_AT 重启 $CONTAINER"
    echo "==> docker   $DOCKER_BIN"
else
    echo "==> 定时重启 已关闭（WITH_RESTART=0）"
fi

case "$MODE" in
    direct) ;;
    sync)   echo "==> 落地目录 $DST" ;;
    *)      die "MODE 只能是 direct 或 sync" ;;
esac

echo
echo "==> 修正脚本行尾符并赋予执行权限"
sed -i 's/\r$//' "$PROJECT/scripts/"*.sh
chmod +x "$PROJECT/scripts/"*.sh

render() {
    local src="$1" dst="$2"
    sed -e "s|@PROJECT@|$PROJECT|g" \
        -e "s|@USER@|$RUN_USER|g" \
        -e "s|@SRC@|$SRC|g" \
        -e "s|@DST@|$DST|g" \
        -e "s|@DAYS@|$DAYS|g" \
        -e "s|@MIN_AGE_SEC@|$MIN_AGE_SEC|g" \
        -e "s|@DOCKER@|$DOCKER_BIN|g" \
        -e "s|@CONTAINER@|$CONTAINER|g" \
        -e "s|@RESTART_AT@|${RESTART_AT:-05:00}|g" \
        "$src" | sudo tee "$dst" >/dev/null
    sudo sed -i 's/\r$//' "$dst"
}

echo "==> 渲染并安装 unit"
render "$UNIT_SRC/asr-worker.service.in" "$UNIT_DST/asr-worker.service"

if [ "$WITH_RESTART" = "1" ]; then
    render "$UNIT_SRC/asr-restart.service.in" "$UNIT_DST/asr-restart.service"
    render "$UNIT_SRC/asr-restart.timer.in" "$UNIT_DST/asr-restart.timer"
else
    # 关掉时顺手清理旧文件，避免留下一份已禁用的 unit 让人困惑
    sudo systemctl disable --now asr-restart.timer 2>/dev/null || true
    sudo rm -f "$UNIT_DST/asr-restart.service" "$UNIT_DST/asr-restart.timer"
fi

if [ "$MODE" = "sync" ]; then
    render "$UNIT_SRC/asr-sync.service.in" "$UNIT_DST/asr-sync.service"
    sudo cp "$UNIT_SRC/asr-sync.timer" "$UNIT_DST"/
    sudo sed -i 's/\r$//' "$UNIT_DST/asr-sync.timer"
    if [ "$SRC" != "$DST" ]; then
        echo
        echo "提示：sync 模式下容器应读落地目录，记得把 .env 改成："
        echo "  IN_DIR_HOST=$DST"
        echo "然后 docker compose -f docker/docker-compose.yml up -d 重建容器。"
    fi
else
    # direct 模式不需要定时同步，避免留下一个空转的定时器
    sudo systemctl disable --now asr-sync.timer 2>/dev/null || true
    sudo rm -f "$UNIT_DST/asr-sync.service" "$UNIT_DST/asr-sync.timer"
fi

echo
echo "==> 重载并启用"
sudo systemctl daemon-reload
sudo systemctl enable --now asr-worker.service
[ "$MODE" = "sync" ] && sudo systemctl enable --now asr-sync.timer
[ "$WITH_RESTART" = "1" ] && sudo systemctl enable --now asr-restart.timer

echo
echo "==> 当前状态"
systemctl --no-pager --lines=0 status asr-worker.service || true
if [ "$MODE" = "sync" ]; then
    systemctl --no-pager list-timers asr-sync.timer || true
fi
if [ "$WITH_RESTART" = "1" ]; then
    systemctl --no-pager list-timers asr-restart.timer || true
    echo "  解析确认:"
    systemd-analyze calendar "*-*-* ${RESTART_AT}:00" 2>/dev/null | sed 's/^/    /' || true
fi

echo
echo "常用命令："
echo "  systemctl status asr-worker                查看容器托管状态"
echo "  docker logs -f asr-transcribe              看转写日志"
echo "  systemctl restart asr-worker               重启（改完 .env 后）"
if [ "$MODE" = "sync" ]; then
    echo "  systemctl start asr-sync.service           立即同步一次"
    echo "  journalctl -u asr-sync -f                  看同步日志"
fi
if [ "$WITH_RESTART" = "1" ]; then
    echo "  systemctl start asr-restart.service        立即重启一次（测定时任务用）"
    echo "  journalctl -u asr-restart -n 20            看定时重启的执行记录"
fi
