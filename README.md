# 在 Linux 读取 PC 供电电压（12V / 5V / 3.3V）

这个目录里是一套可直接使用的方案，针对当前这台机器：

- 主板：**MSI PRO Z690-A DDR4（MS-7D25）**
- Super I/O：**Nuvoton NCT6687D-M**（ISA 0xA20）
- 内核：6.8.0-139-generic
- 当前 `sensors` 只能看到 CPU/GPU/NVMe 温度，**没有 12V/5V/3.3V**，因为 Super I/O 驱动没有加载。

目录内容：

| 文件 | 作用 |
| --- | --- |
| `psu_voltage.py` | 读取电压，并显示 CPU 使用率/频率/功耗；支持 JSON、持续刷新 |
| `setup_nct6687.sh` | 安装/加载 NCT6687D 驱动，安装板级 sensors 配置 |
| `vendor/nct6687d/` | 已下载的 `nct6687d` 驱动源码（含 Z690 PRO-A 的通道映射） |
| `vendor/nct6687d/nct6687.ko` | 已按当前内核预编译好的模块 |

---

## 一、Linux 下有哪些办法

| 方法 | 能读到什么 | 适用场景 | 备注 |
| --- | --- | --- | --- |
| **主板 Super I/O + hwmon** | +12V、+5V、+3.3V、Vcore、DRAM、VCCSA 等 | 绝大多数台式机主板 | 需要 `nct6775` / `nct6687` / `it87` 等驱动；读数是主板分压采样点，不是 PSU 端子 |
| **IPMI / BMC** | 12V、5V、3.3V、风扇、温度、功耗 | 服务器/工作站 | `ipmitool sensor`；需要有 BMC 和 `/dev/ipmi0` |
| **智能 PSU（Corsair AXi/HXi 等）** | 12V/5V/3.3V、电流、功率、风扇 | 支持数字监控的 PSU | 内核 `corsair-psu` 驱动，通过 USB 读 |
| **PMBus PSU** | 12V/5V/3.3V、电流、功率 | 服务器/高端数字电源 | 内核 `pmbus` 驱动，走 I2C/SMBus |
| **外接 INA219 / INA226** | 精确电压 + 电流 + 功率 | 需要测量某一路输出/负载 | I2C 模块 + 分流电阻，精度高，需接线 |
| **USB 功率计 / USB 表** | USB 口的 5V/9V/12V/20V、电流 | 测 USB 设备/PD 供电 | 不能测主板 12V/3.3V 主轨 |
| **万用表** | 任意点电压 | 维修/验证 | 最直接，但要注意安全和探针位置 |

> 重点：台式机主板能否看到 12V/5V/3.3V，取决于 **Super I/O 芯片**以及主板是否把这些采样通道布出来。很多主板只布了部分通道；笔记本通常完全不暴露。

---

## 二、最快开始（本机）

### 1. 持久安装（推荐）

```bash
cd ~/Downloads/mother_board_voltage
sudo ./setup_nct6687.sh
```

脚本会：

1. 检查/安装 `dkms`、编译工具、内核头文件、`lm-sensors`；
2. 用 DKMS 编译安装 `nct6687` 驱动（内核升级后会自动重编）；
3. 安装 Z690 PRO-A 的板级映射：
   `/etc/sensors.d/z690-pro-a.conf`
4. 写入模块参数 `manual=1`：
   `/etc/modprobe.d/nct6687.conf`
5. 阻止内核自带 `nct6683` 与它争用同一个 Super I/O；
6. 安装 RAPL 只读规则，让普通用户能看 CPU 封装功耗；
7. 加载模块，执行 `sensors` 和 `psu_voltage.py`。

成功后会看到类似：

```text
nct6687-isa-0a20
Adapter: ISA adapter
+12V:           12.168 V
+5V:             5.040 V
+3.3V:           3.344 V
Vcore:           1.020 V
DRAM:            1.340 V
CPU SA:          1.100 V
...
```

### 2. 只试一次，不装 DKMS

```bash
cd ~/Downloads/mother_board_voltage
sudo ./setup_nct6687.sh --quick
```

`--quick` 直接 `insmod` 预编译好的 `nct6687.ko`，重启后失效。适合先验证能不能读。

### 3. 之后随时读取

```bash
python3 psu_voltage.py
```

持续刷新：

```bash
python3 psu_voltage.py --watch 2
```

显示所有通道（包括未识别/未接线）：

```bash
python3 psu_voltage.py --all
```

JSON 输出（方便接入监控）：

```bash
python3 psu_voltage.py --json
```

### 4. 查看状态 / 卸载

```bash
./setup_nct6687.sh --check     # 不需要 root
sudo ./setup_nct6687.sh --remove
```

---

## 三、`psu_voltage.py` 用法

```text
python3 psu_voltage.py [选项]

  --watch, -w [SEC]   持续刷新，默认 2 秒
  --interval SEC      刷新间隔
  --json              输出 JSON
  --all, --raw        显示所有电压通道
  --config FILE       额外的板级通道映射
  --no-ipmi           不查询 IPMI/BMC
  --no-color          禁用颜色
  --no-cpu            不显示 CPU 使用率/频率/功耗
  --no-power          不读取 CPU 封装功耗
  --cpu-sample SEC    单次 CPU 使用率采样窗口，默认 0.25 秒
```

输出示例：

```text
CPU  使用率 12.3%   频率 4.20 GHz（最高 4.80 GHz）   封装功耗 35.2 W

CHIP                CH     RAIL          VOLTAGE  RANGE(±5%)     STATUS  NOTE
...
```

### CPU 使用率 / 频率 / 功耗

- **使用率**：读 `/proc/stat` 的两次差值，按所有核心汇总；`--json` 里还会包含每个核心的使用率和频率。
- **频率**：读 `/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq`，显示当前核心平均频率和最高频率；没有 cpufreq 时回退到 `/proc/cpuinfo`。
- **封装功耗**：读 Intel RAPL 的 `/sys/class/powercap/intel-rapl:*/energy_uj`，按时间差计算 package 功率。

RAPL 的 `energy_uj` 默认只有 root 可读。两种解决办法：

```bash
# 方式一：只让当前用户读（通过 udev 规则，重启后仍有效）
sudo ./setup_nct6687.sh --rapl-readable

# 方式二：直接用 root 运行读取脚本
sudo python3 psu_voltage.py
```

装好规则后，普通用户运行 `python3 psu_voltage.py` 就能看到封装功耗。规则只是把能耗计数器设为只读权限，不涉及写操作；`--remove` 会一并删除。

默认只显示主要供电轨和常见次级轨：

- 主要：`+12V`、`+5V`、`+3.3V`、`+3.3VSB`、`+5VSB`、`VBAT`
- 次级：`VCore`、`VCCSA`、`VCCIO`、`DRAM`、`Chipset`、`+1.8V`、`VDDP`

状态判断：

- `OK`：在标称值 ±5% 内
- `WARN`：在 ±5% ~ ±10%
- `FAIL`：超过 ±10%
- `—`：未知通道，不做判断

> `VBAT` 是主板 CMOS 电池，标称 3.0V；低于约 2.7V 就该考虑换电池。

### 自定义通道映射

如果换了主板，或者主板通道标签不对，可以写一个 JSON：

```json
{
  "chips": {
    "nct6687": {
      "in0": { "rail": "+12V", "scale": 12 },
      "in1": { "rail": "+5V", "scale": 5 },
      "in8": { "rail": "+3.3V", "scale": 1 }
    }
  }
}
```

然后：

```bash
python3 psu_voltage.py --config my_rails.json
```

`scale` 是分压倍率。只有驱动处于 `manual=1`、sysfs 标签仍然是 `in0`/`in1` 时才需要乘；如果驱动已经输出 `+12V` 这种标签，脚本会直接使用驱动值，不再乘。

---

## 四、原理与限制

### 1. 读数是怎么来的

主板上的 Nuvoton/ITE Super I/O 芯片有多个 ADC 输入。12V、5V、3.3V 经过电阻分压后接到 ADC，驱动按固定倍率换算成电压：

```text
实际电压 = ADC 原始值 × 分压倍率
```

Z690 PRO-A 的映射（来自 `vendor/nct6687d/sensors.d/Z690_PRO_A.conf`）：

| 通道 | 含义 | 倍率 |
| --- | --- | --- |
| `in0` | +12V | ×12 |
| `in1` | +5V | ×5 |
| `in2` | Vcore | ×1 |
| `in4` | DRAM | ×2 |
| `in6` | CPU AUX | ×2 |
| `in8` | +3.3V | ×1 |

### 2. 精度

- 主板传感器通常**没有校准**，误差 ±2%~±5% 很常见；
- 读数是主板上的采样点，**不是 PSU 输出线端子**；
- 不能反映纹波、瞬态响应、电流、PSU 实际负载能力；
- 12V 读数 11.6V 不一定是 PSU 坏了，可能只是传感器偏差；
- 要判断 PSU 健康，最好用万用表/示波器/电子负载在输出端测量。

### 3. 为什么用 `manual=1`

`nct6687` 驱动默认有一套通用通道映射；不同主板的分压电阻和通道定义不一样。Z690 PRO-A 的精确映射在：

```text
vendor/nct6687d/sensors.d/Z690_PRO_A.conf
```

该配置通过 lm-sensors 的 `compute` 做倍率换算，所以驱动要加 `manual=1` 输出原始值，避免“驱动乘一次、sensors 又乘一次”。

如果你手动去掉 `manual=1`，请同时删掉 `/etc/sensors.d/z690-pro-a.conf`，否则 `sensors` 会重复换算。

### 4. Secure Boot

当前机器的 Secure Boot 是 **disabled**，所以未签名模块可以直接加载。

如果以后打开 Secure Boot，DKMS 编译出的 `nct6687.ko` 默认没有签名，会加载失败。解决办法：

- 关闭 Secure Boot；或
- 用 `mokutil` 注册 MOK 并给模块签名。

---

## 五、常见问题

### Q1：`sensors` 里完全没有 nct6687

```bash
./setup_nct6687.sh --check
dmesg | tail -30
```

常见原因：

- 模块没加载：`sudo modprobe nct6687 manual=1`
- Secure Boot 拒绝未签名模块
- 主板不是 NCT6687D，或芯片被 ACPI 占用
- 内核头文件不匹配，DKMS 编译失败

### Q2：能加载，但 12V/5V/3.3V 是 0 或明显不对

- 该通道在主板上可能没有接线（0V 很常见）；
- 通道映射不对，检查 `sensors.d/Z690_PRO_A.conf`；
- 驱动不是 `manual=1`，或同时装了两套换算配置；
- 用 `python3 psu_voltage.py --all` 看原始通道。

### Q3：只想用内核自带驱动，不想编译

```bash
sudo ./setup_nct6687.sh --in-tree
```

内核 6.8 自带的 `nct6683` 驱动支持 NCT6686D/NCT6687D，但**没有这块主板的板级倍率/标签**，可能只显示原始值或默认标签。只建议临时对比。

也可以手动：

```bash
sudo modprobe -r nct6687
sudo modprobe nct6683 force=1
sensors
```

### Q4：服务器怎么读

```bash
sudo apt install ipmitool
sudo ipmitool sensor | grep -Ei '12v|5v|3.3v|volt'
```

`psu_voltage.py` 检测到 `/dev/ipmi0` 和 `ipmitool` 后会自动合并 BMC 的电压。

### Q5：Corsair 等数字 PSU

内核 `corsair-psu` 驱动会把 PSU 暴露成 hwmon：

```bash
sudo modprobe corsair-psu
sensors
python3 psu_voltage.py
```

具体支持型号和接线见内核文档 `Documentation/hwmon/corsair-psu.rst`。

### Q6：笔记本为什么没有

笔记本通常只暴露：

- 电池电压/电流/剩余电量（`/sys/class/power_supply/BAT*`）
- AC 适配器是否插入（`AC`/`ADP1`）

12V/5V/3.3V 是主板内部轨，EC 一般不会通过标准 hwmon 暴露。需要拆机测量或使用外接 INA219/USB 表。

---

## 六、安全提醒

- 不要用万用表探针随意戳主板带电部位，表笔打滑可能短路；
- 拆 PSU、测 PSU 内部需要专业知识和放电操作，PSU 内有大电容，断电后仍可能存电；
- 如果只是想知道“电压是否正常”，优先用本目录的 hwmon 方案；
- 如果要验证 PSU 带载能力，请用电子负载/专业测试，不要只靠主板传感器。

---

## 七、参考

- lm-sensors：<https://hwmon.wiki.kernel.org/>
- 内核 hwmon 文档：`/usr/share/doc/linux-doc/hwmon/` 或 <https://docs.kernel.org/hwmon/>
- nct6687d 驱动：<https://github.com/Fred78290/nct6687d>
- IPMI：`man ipmitool`
- Corsair PSU 驱动：`Documentation/hwmon/corsair-psu.rst`
- PMBus：`Documentation/hwmon/pmbus.rst`
