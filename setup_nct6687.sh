#!/usr/bin/env bash
# setup_nct6687.sh — 为 MSI PRO Z690-A DDR4 (MS-7D25) 安装/加载 NCT6687D 电压传感器驱动
#
# 用法：
#   sudo ./setup_nct6687.sh            # DKMS 持久安装 + 加载 + 读取
#   sudo ./setup_nct6687.sh --quick    # 仅本次 insmod，不安装 DKMS
#   sudo ./setup_nct6687.sh --in-tree  # 尝试内核自带 nct6683 驱动（可能没有正确倍率/标签）
#   ./setup_nct6687.sh --check         # 查看当前状态（不需要 root）
#   sudo ./setup_nct6687.sh --remove   # 卸载驱动和配置
#   sudo ./setup_nct6687.sh --rapl-readable  # 让普通用户可读 CPU 功耗计数器
#
# 说明：
#   - 驱动源码在 vendor/nct6687d，已在本目录预编译出 nct6687.ko。
#   - 这台主板的 Super I/O 是 Nuvoton NCT6687D-M（ISA 0xA20）。
#   - 本脚本默认使用 manual=1 + sensors.d 板级配置，因此 12V/5V/3.3V
#     的标签和分压倍率是准确的。
#   - Secure Boot 打开时，未签名模块会加载失败；请先关闭 Secure Boot，
#     或自己给 DKMS 模块签名并注册 MOK。

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DRIVER_DIR="$SCRIPT_DIR/vendor/nct6687d"
PREBUILT_KO="$DRIVER_DIR/nct6687.ko"
SENSORS_SRC="$DRIVER_DIR/sensors.d/Z690_PRO_A.conf"
SENSORS_DST="/etc/sensors.d/z690-pro-a.conf"
MODPROBE_CONF="/etc/modprobe.d/nct6687.conf"
LOAD_CONF="/etc/modules-load.d/nct6687.conf"
BLACKLIST_CONF="/etc/modprobe.d/blacklist-nct6683.conf"
RAPL_RULE="/etc/udev/rules.d/99-intel-rapl-readable.rules"
KVER="$(uname -r)"
MODE="dkms"
MANUAL=0

info()  { printf '\033[1;34m[INFO]\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[ OK ]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()   { printf '\033[1;31m[FAIL]\033[0m %s\n' "$*" >&2; }

usage() {
    sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
    exit 0
}

board_name() {
    cat /sys/class/dmi/id/board_name 2>/dev/null \
        || cat /sys/class/dmi/id/product_name 2>/dev/null \
        || echo unknown
}

is_target_board() {
    local name
    name="$(board_name)"
    [[ "$name" == *"MS-7D25"* || "$name" == *"PRO Z690-A"* ]]
}

require_root() {
    if [[ "${EUID}" -ne 0 ]]; then
        info "需要 root 权限，正在通过 sudo 重新运行..."
        if ! command -v sudo >/dev/null 2>&1; then
            err "未找到 sudo，请用 root 用户直接运行：$0 $*"
            exit 1
        fi
        exec sudo -- bash "$SCRIPT_DIR/setup_nct6687.sh" "$@"
    fi
}

check_secure_boot() {
    if command -v mokutil >/dev/null 2>&1; then
        local state
        state="$(mokutil --sb-state 2>&1 || true)"
        info "Secure Boot: $state"
        if [[ "$state" == *"enabled"* ]]; then
            warn "Secure Boot 已启用：未签名模块会被拒绝加载。"
            warn "请关闭 Secure Boot，或为 DKMS 模块签名并注册 MOK。"
        fi
    fi
}

module_loaded() {
    lsmod 2>/dev/null | awk '{print $1}' | grep -qx "nct6687"
}

nct6687_hwmon() {
    local h
    for h in /sys/class/hwmon/hwmon*; do
        [[ -r "$h/name" ]] || continue
        if [[ "$(cat "$h/name" 2>/dev/null)" == "nct6687" ]]; then
            printf '%s\n' "$h"
            return 0
        fi
    done
    return 1
}

show_state() {
    echo
    echo "===== 当前状态 ====="
    echo "主板       : $(board_name)"
    echo "内核       : $KVER"
    echo "驱动源码   : $DRIVER_DIR"
    echo "预编译模块 : $PREBUILT_KO $([[ -f "$PREBUILT_KO" ]] && echo '(存在)' || echo '(不存在)')"
    check_secure_boot
    echo
    if module_loaded; then
        ok "nct6687 模块已加载"
    else
        warn "nct6687 模块未加载"
    fi
    if nct6687_hwmon >/dev/null 2>&1; then
        ok "hwmon 中已出现 nct6687"
    else
        warn "hwmon 中没有 nct6687"
    fi
    echo
    echo "----- hwmon 芯片 -----"
    local h
    for h in /sys/class/hwmon/hwmon*; do
        [[ -r "$h/name" ]] || continue
        printf '  %-10s %s\n' "$(basename "$h")" "$(cat "$h/name" 2>/dev/null)"
    done
    echo
    if command -v sensors >/dev/null 2>&1; then
        echo "----- sensors: nct6687 -----"
        sensors nct6687-* 2>/dev/null || echo "  (无 nct6687 数据)"
        echo
    fi
    echo "----- psu_voltage.py --all -----"
    if command -v python3 >/dev/null 2>&1; then
        python3 "$SCRIPT_DIR/psu_voltage.py" --all || true
    else
        warn "未找到 python3"
    fi
}

ensure_deps_dkms() {
    local missing=()
    command -v dkms   >/dev/null 2>&1 || missing+=("dkms")
    command -v make   >/dev/null 2>&1 || missing+=("build-essential")
    command -v gcc    >/dev/null 2>&1 || missing+=("gcc")
    [[ -d "/lib/modules/$KVER/build" ]] || missing+=("linux-headers-$KVER")
    command -v sensors >/dev/null 2>&1 || missing+=("lm-sensors")

    if (( ${#missing[@]} == 0 )); then
        return 0
    fi

    warn "缺少依赖: ${missing[*]}"
    if command -v apt-get >/dev/null 2>&1; then
        info "尝试通过 apt-get 安装..."
        apt-get update
        # 去重
        local pkgs=()
        local p
        for p in "${missing[@]}"; do
            [[ " ${pkgs[*]} " == *" $p "* ]] || pkgs+=("$p")
        done
        DEBIAN_FRONTEND=noninteractive apt-get install -y "${pkgs[@]}"
    else
        err "非 apt 系统，请手动安装上述依赖后重试。"
        exit 1
    fi
}

install_sensors_conf() {
    if ! is_target_board; then
        warn "未识别为 MS-7D25 / Z690 PRO-A，跳过板级 sensors 配置。"
        warn "将使用驱动自带默认映射；如需精确标签，请参考 vendor/nct6687d/sensors.d/。"
        MANUAL=0
        return 0
    fi

    if [[ ! -f "$SENSORS_SRC" ]]; then
        warn "找不到 $SENSORS_SRC，跳过板级配置。"
        MANUAL=0
        return 0
    fi

    install -Dm644 "$SENSORS_SRC" "$SENSORS_DST"
    MANUAL=1
    ok "已安装板级 sensors 配置: $SENSORS_DST"

    cat > "$MODPROBE_CONF" <<'EOF'
# 由 mother_board_voltage/setup_nct6687.sh 生成
# manual=1: 驱动输出原始值，由 /etc/sensors.d/z690-pro-a.conf 做标签和倍率换算
options nct6687 manual=1
EOF
    ok "已写入模块参数: $MODPROBE_CONF"
}

blacklist_intree() {
    # nct6683 与 nct6687 会争用同一个 Super I/O，避免自动加载冲突。
    cat > "$BLACKLIST_CONF" <<'EOF'
# 由 mother_board_voltage/setup_nct6687.sh 生成
# 避免内核自带 nct6683 与 nct6687 争用同一个 NCT6687D Super I/O
blacklist nct6683
EOF
    modprobe -r nct6683 2>/dev/null || true
    ok "已阻止 nct6683 自动加载"
}

install_rapl_rule() {
    # Intel RAPL 的 energy_uj 默认只有 root 可读。这个 udev 规则把
    # package/core/uncore 的能耗计数器设为所有用户可读，从而让普通用户
    # 也能计算 CPU 封装功耗。只读权限，不涉及写操作。
    cat > "$RAPL_RULE" <<'EOF'
# 由 mother_board_voltage/setup_nct6687.sh 生成
# 允许普通用户读取 Intel RAPL 能耗计数器，用于计算 CPU 功耗
SUBSYSTEM=="powercap", KERNEL=="intel-rapl:*", RUN+="/bin/chmod 0444 /sys/class/powercap/%k/energy_uj"
EOF
    udevadm control --reload-rules 2>/dev/null || true
    udevadm trigger --subsystem-match=powercap 2>/dev/null || true
    chmod 0444 /sys/class/powercap/intel-rapl:*/energy_uj 2>/dev/null || true
    ok "已安装 RAPL 只读权限规则: $RAPL_RULE"
    if [[ -r /sys/class/powercap/intel-rapl:0/energy_uj ]]; then
        ok "当前用户已可读取 RAPL 能耗计数器"
    else
        warn "当前仍不可读；重启后生效，或直接使用: sudo python3 psu_voltage.py"
    fi
}

install_dkms() {
    if [[ ! -d "$DRIVER_DIR" ]]; then
        err "找不到驱动目录: $DRIVER_DIR"
        return 1
    fi
    info "通过 DKMS 编译并安装 nct6687..."
    (
        cd "$DRIVER_DIR"
        make dkms/install
    )
    depmod -a "$KVER"
    cat > "$LOAD_CONF" <<'EOF'
# 由 mother_board_voltage/setup_nct6687.sh 生成
nct6687
EOF
    ok "DKMS 安装完成，开机自动加载已启用"
}

quick_build() {
    if [[ ! -f "$PREBUILT_KO" ]] || \
       ! modinfo -F vermagic "$PREBUILT_KO" 2>/dev/null | grep -q "^${KVER} "; then
        info "预编译模块不存在或与当前内核不匹配，开始编译..."
        if [[ ! -d "/lib/modules/$KVER/build" ]]; then
            err "缺少内核头文件 /lib/modules/$KVER/build，请先安装 linux-headers-$KVER。"
            exit 1
        fi
        (
            cd "$DRIVER_DIR"
            make modules
        )
    fi
}

load_module() {
    modprobe -r nct6687 2>/dev/null || true
    modprobe -r nct6683 2>/dev/null || true

    local params=()
    if (( MANUAL == 1 )); then
        params+=("manual=1")
    fi

    if [[ "$MODE" == "quick" ]]; then
        quick_build
        info "使用 insmod 加载预编译模块（仅本次有效）..."
        insmod "$PREBUILT_KO" "${params[@]}" || {
            warn "insmod 失败，尝试 force=1..."
            insmod "$PREBUILT_KO" "${params[@]}" force=1
        }
    else
        info "使用 modprobe 加载 nct6687..."
        modprobe nct6687 "${params[@]}" || {
            warn "modprobe 失败，尝试直接 insmod 预编译模块..."
            quick_build
            insmod "$PREBUILT_KO" "${params[@]}" force=1
        }
    fi

    sleep 1
    if nct6687_hwmon >/dev/null 2>&1; then
        ok "nct6687 已加载，hwmon 设备: $(nct6687_hwmon)"
    else
        err "模块加载后仍未发现 nct6687 hwmon。"
        echo "----- dmesg 最后 30 行 -----"
        dmesg 2>/dev/null | tail -30 || true
        echo "----------------------------"
        err "常见原因：Secure Boot 未签名、I/O 端口被 ACPI 占用、主板型号不匹配。"
        return 1
    fi
}

run_reader() {
    echo
    if command -v sensors >/dev/null 2>&1; then
        echo "===== sensors: nct6687 ====="
        sensors nct6687-* 2>/dev/null || true
        echo
    fi
    if command -v python3 >/dev/null 2>&1; then
        python3 "$SCRIPT_DIR/psu_voltage.py" || true
    else
        warn "未找到 python3，无法运行 psu_voltage.py"
    fi
}

in_tree() {
    require_root "$@"
    warn "使用内核自带 nct6683 驱动。注意：它可能只给原始值/默认标签，"
    warn "12V/5V/3.3V 的倍率可能不正确，仅作为临时对比。"
    modprobe -r nct6687 2>/dev/null || true
    if ! modprobe nct6683 force=1; then
        err "内核自带 nct6683 加载失败（可能不支持该芯片 ID）。"
        exit 1
    fi
    sleep 1
    show_state
}

remove_all() {
    require_root "$@"
    info "卸载 nct6687..."
    modprobe -r nct6687 2>/dev/null || true

    if command -v dkms >/dev/null 2>&1; then
        dkms remove nct6687d/1 --all 2>/dev/null || true
    fi

    rm -f "$SENSORS_DST" "$MODPROBE_CONF" "$LOAD_CONF" "$BLACKLIST_CONF" "$RAPL_RULE"
    udevadm control --reload-rules 2>/dev/null || true
    depmod -a "$KVER" 2>/dev/null || true

    ok "已移除驱动、模块参数、开机加载配置和 sensors 配置。"
    echo "预编译文件保留在: $DRIVER_DIR"
}

main() {
    case "${1:-}" in
        -h|--help|help)
            usage
            ;;
        --check|check)
            show_state
            ;;
        --quick|quick)
            MODE="quick"
            require_root "$@"
            check_secure_boot
            install_sensors_conf
            blacklist_intree
            install_rapl_rule
            load_module
            run_reader
            warn "本次为 --quick 模式；重启后失效。持久安装请运行: sudo $0"
            ;;
        --in-tree|in-tree)
            in_tree "$@"
            ;;
        --rapl-readable|rapl-readable)
            require_root "$@"
            install_rapl_rule
            ;;
        --remove|--uninstall|remove|uninstall)
            remove_all "$@"
            ;;
        ""|--dkms|--install)
            require_root "$@"
            info "主板: $(board_name)"
            info "内核: $KVER"
            check_secure_boot
            ensure_deps_dkms
            install_sensors_conf
            blacklist_intree
            install_rapl_rule
            if dkms status nct6687d/1 2>/dev/null | grep -F "$KVER" | grep -q "installed"; then
                info "DKMS 模块已安装（$KVER），跳过重装。"
            else
                if ! install_dkms; then
                    warn "DKMS 安装失败，降级为本次 insmod。"
                    MODE="quick"
                fi
            fi
            if module_loaded && nct6687_hwmon >/dev/null 2>&1; then
                info "nct6687 已加载，跳过重载。"
            else
                load_module
            fi
            run_reader
            echo
            ok "完成。以后可直接运行: python3 $SCRIPT_DIR/psu_voltage.py"
            info "查看状态: $0 --check"
            info "卸载    : sudo $0 --remove"
            ;;
        *)
            err "未知参数: $1"
            usage
            ;;
    esac
}

main "$@"
