#!/usr/bin/env bash
# OpenMV H7 Plus 本地开发辅助脚本：容器化运行、串口热插拔透传、抓帧与刷固件。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${OMV_IMAGE:-openmv-h7p:latest}"
DOCKER_ARGS=()
GUI_REQUESTED=0

usage() {
    cat <<'EOF'
用法:
  ./scripts/omv.sh [--gui] <子命令> [参数...]

全局选项:
  --gui                 转发 X11 图形界面（依赖 /tmp/.X11-unix 与 DISPLAY）
  OMV_GUI=1             等价于 --gui
  OMV_PRIVILEGED=1      以特权模式运行容器（调试用，谨慎使用）
  OMV_IMAGE=<name>      使用其他镜像名（默认 openmv-h7p:latest）
  OMV_PREVIEW_PORT=<N>  preview 网页图传端口（默认 8088）

子命令:
  build                 构建/重新构建镜像 openmv-h7p:latest
  test                  在容器内运行 tests/smoke_test.sh
  detect                检查 lsusb、串口节点、mpremote 与 dfu-util 可见设备
  shell                 进入容器交互式 bash
  run <script.py> [...] 在 OpenMV 上运行脚本，其余参数原样传给 omv_run.py
  capture <script.py> [out.png]
                        运行脚本并抓取一帧保存为 PNG（默认 capture.png）
  preview [script.py] [参数...]
                        启动浏览器实时 MJPEG 图传（默认 watch_alert.py，端口 8088）
  repl [port]           通过 mpremote 连接 REPL（默认 auto）
  watch [参数...]       启动人像/移动监控并通过 QQ 邮箱发送抓拍告警（默认 watch_alert.py）
  stop                  停止后台/其他终端正在运行的监控或预览容器
  status                查看监控/预览容器运行状态与最近日志
  flash <firmware.bin>  dfu-util 刷写固件，例如 flash firmware.bin
  help | --help | -h    显示本帮助

示例:
  ./scripts/omv.sh build
  ./scripts/omv.sh detect
  ./scripts/omv.sh run examples/cam_smoke.py --timeout 8
  ./scripts/omv.sh capture examples/cam_smoke.py capture.png
  ./scripts/omv.sh repl
  ./scripts/omv.sh preview test.py
  ./scripts/omv.sh watch --test-email
  ./scripts/omv.sh watch --cooldown 60
  ./scripts/omv.sh flash OpenMV_Firmware_v5.0.0.bin
EOF
}

# 组装所有 docker run 共用的参数（镜像、工作区、串口设备、权限）。
add_common_args() {
    if [ "$GUI_REQUESTED" -eq 1 ] || [ "${OMV_GUI:-0}" = "1" ]; then
        if [ -n "${DISPLAY:-}" ] && [ -d /tmp/.X11-unix ]; then
            DOCKER_ARGS+=(-e "DISPLAY=${DISPLAY}" -v /tmp/.X11-unix:/tmp/.X11-unix)
            echo "[info] 已透传 X11 显示 (DISPLAY=${DISPLAY})" >&2
        else
            DOCKER_ARGS+=(-e SDL_VIDEODRIVER=dummy)
            echo "[info] 未找到可用的 X11 显示，使用 SDL_VIDEODRIVER=dummy" >&2
        fi
    else
        DOCKER_ARGS+=(-e SDL_VIDEODRIVER=dummy)
    fi

    DOCKER_ARGS+=(-v "${ROOT_DIR}:/workspace" -w /workspace)

    # 热插拔时只是当时存在的节点会被透传；插拔后需要重新执行脚本。
    shopt -s nullglob
    for dev in /dev/ttyACM* /dev/ttyUSB*; do
        DOCKER_ARGS+=(--device "${dev}")
    done
    [ -d /dev/bus/usb ] && DOCKER_ARGS+=(-v /dev/bus/usb:/dev/bus/usb)
    DOCKER_ARGS+=(
        --device-cgroup-rule='c 166:* rwm'
        --device-cgroup-rule='c 189:* rwm'
    )

    if [ "${OMV_PRIVILEGED:-0}" = "1" ]; then
        DOCKER_ARGS+=(--privileged)
    fi
}

# shell/repl 这类需要交互的命令才加 -i；有 TTY 时再加 -t。
interactive_args() {
    DOCKER_TTY_ARGS=(-i)
    if [ -t 0 ] && [ -t 1 ]; then
        DOCKER_TTY_ARGS=(-it)
    fi
}

build_cmd() {
    docker build -t "${IMAGE}" "${ROOT_DIR}"
}

test_cmd() {
    add_common_args
    docker run --rm "${DOCKER_ARGS[@]}" "${IMAGE}" bash tests/smoke_test.sh
}

detect_cmd() {
    add_common_args
    docker run --rm "${DOCKER_ARGS[@]}" "${IMAGE}" bash -c '
        echo "=== lsusb ==="
        lsusb 2>/dev/null || true

        echo "=== /dev/ttyACM* /dev/ttyUSB* ==="
        shopt -s nullglob
        tty_list=(/dev/ttyACM* /dev/ttyUSB*)
        if [ ${#tty_list[@]} -eq 0 ]; then
            echo "未发现串口设备 (/dev/ttyACM* /dev/ttyUSB*)"
        else
            ls -l "${tty_list[@]}"
        fi

        echo "=== mpremote 连接列表 ==="
        mpremote connect list 2>&1 || true

        echo "=== dfu-util 可用设备 ==="
        dfu-util -l 2>&1 || true
        echo

        if [ -z "${tty_list[0]+x}" ] && [ ${#tty_list[@]} -eq 0 ]; then
            echo "提示: 当前容器内没有看到 OpenMV 串口。"
            echo "      请检查 USB 连接/数据线，并在插拔后重新执行本命令以透传新节点。"
        fi
    '
}

shell_cmd() {
    add_common_args
    interactive_args
    docker run --rm "${DOCKER_TTY_ARGS[@]}" "${DOCKER_ARGS[@]}" "${IMAGE}" bash
}

run_cmd() {
    if [ $# -lt 1 ]; then
        echo "用法: $0 run <script.py> [omv_run.py 参数...]" >&2
        exit 1
    fi
    local script="$1"
    shift
    add_common_args
    exec docker run --rm "${DOCKER_ARGS[@]}" "${IMAGE}" \
        python3 scripts/omv_run.py --script "${script}" "$@"
}

capture_cmd() {
    if [ $# -lt 1 ]; then
        echo "用法: $0 capture <script.py> [out.png] [omv_run.py 参数...]" >&2
        exit 1
    fi
    local script="$1"
    shift
    local out="capture.png"
    if [ $# -ge 1 ] && [[ "$1" != -* ]]; then
        out="$1"
        shift
    fi
    add_common_args
    exec docker run --rm "${DOCKER_ARGS[@]}" "${IMAGE}" \
        python3 scripts/omv_run.py --script "${script}" --save-frame "${out}" "$@"
}

repl_cmd() {
    local port="${1:-auto}"
    add_common_args
    interactive_args
    docker run --rm "${DOCKER_TTY_ARGS[@]}" "${DOCKER_ARGS[@]}" "${IMAGE}" \
        mpremote connect "${port}" repl
}

ensure_serial_free() {
    local target="$1"
    local running
    for name in "${OMV_WATCH_CONTAINER:-openmv-watch}" "${OMV_PREVIEW_CONTAINER:-openmv-preview}"; do
        running=$(docker ps --format '{{.Names}}' | grep -x "${name}" || true)
        if [ -n "${running}" ]; then
            echo "错误: 容器 ${name} 正在占用 OpenMV 串口；如需先停止请执行: $0 stop" >&2
            exit 1
        fi
    done
    if docker ps -a --format '{{.Names}}' | grep -qx "${target}"; then
        docker rm -f "${target}" >/dev/null 2>&1 || true
    fi
}

watch_cmd() {
    local cname="${OMV_WATCH_CONTAINER:-openmv-watch}"
    ensure_serial_free "${cname}"

    # 支持从 gitignored 的 .omv.local 读取本机私有覆盖配置（如 OMV_MAIL_ENV_FILE / OMV_ALERT_TO）
    if [ -f "${ROOT_DIR}/.omv.local" ]; then
        set -a
        # shellcheck disable=SC1091
        . "${ROOT_DIR}/.omv.local"
        set +a
    fi

    add_common_args
    local env_file="${OMV_MAIL_ENV_FILE:-}"
    if [ -z "${env_file}" ] && [ -f "${ROOT_DIR}/.env" ]; then
        env_file="${ROOT_DIR}/.env"
    fi
    if [ -n "${env_file}" ] && [ -f "${env_file}" ]; then
        DOCKER_ARGS+=(-v "${env_file}:/run/secrets/mail.env:ro")
    fi
    if [ -n "${OMV_ALERT_TO:-}" ]; then
        DOCKER_ARGS+=(-e "OMV_ALERT_TO=${OMV_ALERT_TO}")
    fi
    exec docker run --rm --init --name "${cname}" "${DOCKER_ARGS[@]}" "${IMAGE}" \
        python3 scripts/omv_watch.py "$@"
}

preview_cmd() {
    local cname="${OMV_PREVIEW_CONTAINER:-openmv-preview}"
    ensure_serial_free "${cname}"

    local script="watch_alert.py"
    if [ $# -ge 1 ] && [[ "$1" != -* ]]; then
        script="$1"
        shift
    fi

    local http_port="${OMV_PREVIEW_PORT:-8088}"
    local prev=""
    for arg in "$@"; do
        if [ "${prev}" = "--http-port" ]; then
            http_port="${arg}"
            prev=""
        elif [[ "${arg}" == --http-port=* ]]; then
            http_port="${arg#*=}"
        else
            prev="${arg}"
        fi
    done

    add_common_args
    exec docker run --rm --init --name "${cname}" \
        -p "127.0.0.1:${http_port}:${http_port}" \
        "${DOCKER_ARGS[@]}" "${IMAGE}" \
        python3 scripts/omv_preview.py --script "${script}" "$@"
}

stop_cmd() {
    local stopped=0
    for cname in "${OMV_WATCH_CONTAINER:-openmv-watch}" "${OMV_PREVIEW_CONTAINER:-openmv-preview}"; do
        if docker ps --format '{{.Names}}' | grep -qx "${cname}"; then
            echo "正在停止容器 ${cname} ..."
            docker stop -t 5 "${cname}" >/dev/null
            echo "已停止 ${cname}。"
            stopped=1
        elif docker ps -a --format '{{.Names}}' | grep -qx "${cname}"; then
            docker rm -f "${cname}" >/dev/null 2>&1 || true
            echo "已清理已退出容器 ${cname}。"
            stopped=1
        fi
    done
    if [ "${stopped}" -eq 0 ]; then
        echo "当前没有运行中的监控或预览容器。"
    fi
}

status_cmd() {
    for cname in "${OMV_WATCH_CONTAINER:-openmv-watch}" "${OMV_PREVIEW_CONTAINER:-openmv-preview}"; do
        docker ps -a --filter "name=^/${cname}$"
        if docker ps --format '{{.Names}}' | grep -qx "${cname}"; then
            echo "=== ${cname} 最近日志 ==="
            docker logs --tail 20 "${cname}" 2>&1 || true
        fi
    done
}

flash_cmd() {
    if [ $# -lt 1 ]; then
        echo "用法: $0 flash <firmware.bin|dfu> [dfu-util 额外参数，例如 -s 0x08020000:leave]" >&2
        exit 1
    fi
    local firmware="$1"
    shift
    echo "刷写前请确认固件文件与板卡型号匹配（H7 Plus R3），并确保板子处于 DFU 模式。" >&2
    echo "注意：若刷写裸 .bin 文件，请按板型固件说明附加 -s <起始地址>:leave（例如 OpenMV 主固件分区）。" >&2
    add_common_args
    docker run --rm "${DOCKER_ARGS[@]}" "${IMAGE}" bash -c '
        set -e
        fw="$1"
        shift
        echo "---- dfu-util -l ----"
        dfu-util -l
        echo "---- 开始刷写 ----"
        dfu-util -a 0 "$@" -D "${fw}"
        echo "---- 刷写完成 ----"
    ' _ "${firmware}" "$@"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --gui)
            GUI_REQUESTED=1
            shift
            ;;
        *)
            break
            ;;
    esac
done

case "${1:-}" in
    build)      build_cmd ;;
    test)       test_cmd ;;
    detect)     detect_cmd ;;
    shell)      shell_cmd ;;
    run)        shift; run_cmd "$@" ;;
    capture)    shift; capture_cmd "$@" ;;
    repl)       shift; repl_cmd "$@" ;;
    preview)    shift; preview_cmd "$@" ;;
    watch)      shift; watch_cmd "$@" ;;
    stop)       stop_cmd ;;
    status)     status_cmd ;;
    flash)      shift; flash_cmd "$@" ;;
    help|-h|--help) usage ;;
    *)
        if [ $# -eq 0 ]; then
            usage
            exit 0
        fi
        echo "未知子命令: $1" >&2
        echo "运行 $0 help 查看用法。" >&2
        exit 2
        ;;
esac
