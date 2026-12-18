#!/usr/bin/env bash
# ===========================================================================
#  termux_file_server 后台管理脚本（Termux / Android）
#
#  用法：
#      ./fserver.sh start      后台启动（立刻返回，不占用终端）
#      ./fserver.sh stop       停止
#      ./fserver.sh restart    重启
#      ./fserver.sh status     查看状态和访问地址
#      ./fserver.sh logs       看最近 40 行日志
#      ./fserver.sh tail       实时跟踪日志（Ctrl+C 退出，不影响服务）
#      ./fserver.sh fg         前台运行（调试用，Ctrl+C 退出）
#
#  可调环境变量（写在命令前面即可）：
#      PORT=9000 SERVE_DIR=~/storage/shared/Download ./fserver.sh start
#      EXTRA_ARGS="--no-token"        # 关闭令牌校验
#
#  停止的其它办法：
#      ./fserver.sh stop
#      kill $(cat ~/.termux_file_server/server.pid)
#      pkill -f termux_file_server.py
# ===========================================================================

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PY_SCRIPT="$SCRIPT_DIR/termux_file_server.py"
# python 脚本和这个文件放在同一个文件夹下

RUN_DIR="${RUN_DIR:-$HOME/.termux_file_server}"
PID_FILE="$RUN_DIR/server.pid"
LOG_FILE="$RUN_DIR/server.log"

PORT="${PORT:-8443}"
SERVE_DIR="${SERVE_DIR:-$SCRIPT_DIR/files}"
# 下载的文件默认会放置在当前文件所在文件夹的 ./files/ 内部
PYTHON="${PYTHON:-python}"
EXTRA_ARGS="${EXTRA_ARGS:-}"

# ---------- 工具函数 ----------

read_pid() {
    [ -f "$PID_FILE" ] && cat "$PID_FILE" 2>/dev/null | tr -d '[:space:]'
}

# 判断 PID 是否还活着。Linux 上再核对一次 /proc/<pid>/cmdline，
# 防止 PID 被系统复用后误杀别的进程。
pid_alive() {
    pid="$1"
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    if [ -r "/proc/$pid/cmdline" ]; then
        tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q "termux_file_server.py" || return 1
    fi
    return 0
}

# 从日志里捞出启动时打印的访问地址（直接匹配 URL，不依赖中文提示的编码）
print_url() {
    url="$(grep -aoE 'https://127\.0\.0\.1:[0-9]+/[^[:space:]]*' "$LOG_FILE" 2>/dev/null | tail -n 1)"
    if [ -n "$url" ]; then
        echo "  打开地址 : $url"
    else
        echo "  （没读到访问地址，看日志：$LOG_FILE）"
    fi
    return 0
}

wake_lock() {
    # 拿住唤醒锁，避免息屏后 CPU 被 Android 冻结导致连接超时
    if command -v termux-wake-lock >/dev/null 2>&1; then
        termux-wake-lock 2>/dev/null && echo "  已获取唤醒锁（防止息屏休眠）"
    fi
}

wake_unlock() {
    command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock 2>/dev/null
    return 0
}

# ---------- 子命令 ----------

do_start() {
    [ -f "$PY_SCRIPT" ] || { echo "找不到 $PY_SCRIPT" >&2; exit 1; }

    old="$(read_pid)"
    if pid_alive "$old"; then
        echo "服务已经在运行（PID $old）"
        print_url
        return 0
    fi

    command -v "$PYTHON" >/dev/null 2>&1 || {
        echo "找不到 $PYTHON，请先执行：pkg install python" >&2; exit 1; }

    mkdir -p "$RUN_DIR" "$SERVE_DIR" || exit 1
    : > "$LOG_FILE"          # 每次启动清空旧日志

    echo "正在启动…（端口 $PORT，目录 $SERVE_DIR）"
    wake_lock

    # setsid 让它脱离当前会话，关掉 shell / 退出 Termux 会话都不会被挂断
    if command -v setsid >/dev/null 2>&1; then
        # shellcheck disable=SC2086
        nohup setsid "$PYTHON" -u -X utf8 "$PY_SCRIPT" -p "$PORT" -d "$SERVE_DIR" $EXTRA_ARGS \
            >> "$LOG_FILE" 2>&1 &
    else
        # shellcheck disable=SC2086
        nohup "$PYTHON" -u -X utf8 "$PY_SCRIPT" -p "$PORT" -d "$SERVE_DIR" $EXTRA_ARGS \
            >> "$LOG_FILE" 2>&1 &
    fi
    pid=$!
    echo "$pid" > "$PID_FILE"

    # 就绪信号只有一个：日志里出现监听地址。最多等 15 秒。
    # （不要在这里提前判活/判死——进程刚 fork 时探测可能返回假阴性，
    #   过早判定会把一个其实还活着的服务误报成失败。）
    ready=0
    i=0
    while [ "$i" -lt 30 ]; do
        if grep -aq "https://127.0.0.1:" "$LOG_FILE" 2>/dev/null; then
            ready=1
            break
        fi
        sleep 0.5
        i=$((i + 1))
    done

    if [ "$ready" -eq 1 ]; then
        echo "已启动，PID $pid"
        print_url
        echo "  日志文件 : $LOG_FILE"
        echo "  停止服务 : $0 stop"
        return 0
    fi

    sleep 1
    if pid_alive "$pid"; then
        echo "已启动，PID $pid（启动较慢，暂时没读到地址）"
        echo "  稍后用 $0 status 查看，或看日志：$LOG_FILE"
        return 0
    fi

    echo "启动失败，日志如下：" >&2
    tail -n 20 "$LOG_FILE" >&2
    rm -f "$PID_FILE"
    wake_unlock
    return 1
}

do_stop() {
    pid="$(read_pid)"
    if ! pid_alive "$pid"; then
        echo "服务没有在运行"
        rm -f "$PID_FILE"
        wake_unlock
        return 0
    fi

    echo "正在停止 PID $pid …"
    kill "$pid" 2>/dev/null          # 先 SIGTERM，让它走正常清理流程

    i=0
    while [ "$i" -lt 20 ]; do
        pid_alive "$pid" || break
        sleep 0.5
        i=$((i + 1))
    done

    if pid_alive "$pid"; then
        echo "优雅退出超时，强制结束"
        kill -9 "$pid" 2>/dev/null
        sleep 0.5
    fi

    # 兜底：PID 文件丢了也能停干净
    pkill -f "termux_file_server.py" 2>/dev/null

    rm -f "$PID_FILE"
    wake_unlock
    echo "已停止"
}

do_status() {
    pid="$(read_pid)"
    if pid_alive "$pid"; then
        echo "状态     : 运行中"
        echo "PID      : $pid"
        echo "端口     : $PORT"
        echo "服务目录 : $SERVE_DIR"
        print_url
        echo "日志     : $LOG_FILE"
    else
        echo "状态     : 未运行"
        [ -f "$PID_FILE" ] && echo "（发现残留的 PID 文件，执行 start 会自动覆盖）"
    fi
}

do_logs() {
    [ -f "$LOG_FILE" ] || { echo "还没有日志文件"; return 0; }
    tail -n 40 "$LOG_FILE"
}

do_tail() {
    [ -f "$LOG_FILE" ] || { echo "还没有日志文件"; return 0; }
    echo "（Ctrl+C 退出跟踪，服务不受影响）"
    tail -f "$LOG_FILE"
}

do_fg() {
    [ -f "$PY_SCRIPT" ] || { echo "找不到 $PY_SCRIPT" >&2; exit 1; }
    mkdir -p "$SERVE_DIR"
    # shellcheck disable=SC2086
    exec "$PYTHON" -u -X utf8 "$PY_SCRIPT" -p "$PORT" -d "$SERVE_DIR" $EXTRA_ARGS
}

usage() {
    sed -n '3,20p' "$0" | sed 's/^# \{0,1\}//'
}

# ---------- 入口 ----------

case "${1:-}" in
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_stop; echo; do_start ;;
    status)  do_status ;;
    logs)    do_logs ;;
    tail)    do_tail ;;
    fg)      do_fg ;;
    ""|-h|--help|help) usage ;;
    *) echo "未知命令：$1" >&2; echo; usage; exit 1 ;;
esac
