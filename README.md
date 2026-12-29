# tv-rc-bridge

> 将智能安卓电视的蓝牙遥控器无缝桥接为 **Linux Wayland / X11 原生虚拟遥控器与鼠标设备**，零电视端 APK、零硬件改造、自动感知 HDMI 信号源与电视系统弹窗。

当你的 Linux 主机（尤其是 **KDE Plasma Bigscreen / Kodi / Steam Big Picture / HTPC**）接在智能安卓电视上，但显卡不支持 HDMI-CEC、又不想额外再拿一把键鼠时，这个项目可以直接复用电视原装蓝牙遥控器来控制 Linux。

---

## 工作原理

```text
[电视蓝牙遥控器 (BLE HID)]
         │
         ▼
[智能安卓电视 (LAN ADB)]
  └── /data/local/tmp/tv_rc_bridge (~50KB 静态 C 分流器，无需 Root / 无需装 APK)
        ├── 命中 Linux HDMI 纯全屏画面 → EVIOCGRAB 独占遥控器
        │     ├── Linux 键（方向/确认/返回/主页/菜单/模式切换键）──► ADB 管道 ──► Linux 主机
        │     └── 电视键（音量/静音/电源/信号源/便捷面板）──► 电视 /dev/uinput 原样回注 Android
        └── 切出信号源 或 电视弹出任意 Dialog/悬浮窗 → 自动 GRAB 0 释放控制权给电视
         │
         ▼
[Linux 主机守护进程 (rc_bridge.py + systemd)]
  ├── 信号源 & 电视弹窗三重守卫（HDMI 信号源 + mCurrentFocus + 可见窗口数）
  ├── 短按/长按分离引擎 & 60Hz 二次加速平滑鼠标引擎
  └── /dev/uinput 虚拟组合设备（Wayland / KWin / X11 原生识别）
```

## 核心特性

* **零电视端 APK、零无障碍保活**：利用 Android TV 网络 ADB `shell` 自带的 `input` / `uhid` 组权限，仅在连接时运行极简静态 C 分流器。
* **彻底解决按键冲突**：
  * 在 Linux HDMI 画面下，**连续按返回不会误退出信号源**，**短按菜单不会弹出电视设置**。
  * **音量、静音、电源、信号源、便捷面板**等电视控制键毫秒级原样回注给 Android，长按调音量丝滑原生。
* **全自动弹窗让权**：检测到电视弹出任何系统悬浮窗（如便捷面板）或同包名 Dialog（如信号源设置弹窗）时，自动释放独占将遥控器交还电视；关闭弹窗后约 0.4 秒自动无缝切回 Linux。
* **零死锁安全机制**：`EVIOCGRAB` 绑定在进程描述符上。Linux 关机、重启或网络/ADB 断开时，电视端分流器收到 `stdin EOF` 立刻退出，内核自动释放遥控器，永远不会导致电视遥控器失联。
* **Wayland / Plasma Bigscreen 原生双模式**：
  * **遥控器模式（默认）**：标准方向键、`Enter`、`Esc`、`Menu`、`LeftMeta`（回 Bigscreen 主屏）。
  * **鼠标模拟模式**：60Hz 二次加速曲线平滑移动指针，确认=左键（支持长按拖拽），返回=右键。

---

## 目录结构

```text
tv-rc-bridge/
├── rc_bridge.py             # Linux 端守护进程（uinput 虚拟设备 + 鼠标引擎 + 信号源守卫）
├── tv/
│   └── tv_rc_bridge.c       # 电视端轻量 C 内核级 evdev 分流器（无外部依赖）
├── build_tv_bridge.sh       # ARMv7 静态交叉编译脚本（支持 zig / arm-gcc / docker）
├── config.example.json      # 配置模板（复制为 config.json 使用）
├── 99-tv-rc-uinput.rules    # /dev/uinput 普通用户权限 udev 规则
├── tv-rc-bridge.service     # systemd --user 开机自启服务模板
└── LICENSE                  # MIT License
```

---

## 快速部署（Linux 主机）

### 1. 安装依赖

```bash
# Arch Linux / SteamOS / EndeavourOS
sudo pacman -S android-tools python-evdev libnotify zig

# Debian / Ubuntu
sudo apt install adb python3-evdev libnotify-bin gcc-arm-linux-gnueabihf

# Fedora
sudo dnf install android-tools python3-evdev libnotify zig
```

### 2. 配置 `/dev/uinput` 普通用户权限

```bash
sudo cp 99-tv-rc-uinput.rules /etc/udev/rules.d/
sudo usermod -aG input "$USER"
sudo modprobe uinput
sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput
```

> 加入 `input` 组后如未生效，请重新登录桌面会话。

### 3. 编译电视端分流器

```bash
chmod +x build_tv_bridge.sh rc_bridge.py
./build_tv_bridge.sh
```

> 如果想先免编译快速试用，可运行 `python3 rc_bridge.py --readonly`（只读模式，不拦截电视自身响应）。

### 4. 创建并修改配置

```bash
cp config.example.json config.json
```

修改 `config.json` 中的 `tv_ip`（电视局域网 IP）。如果使用非创维电视，请参考下方「适配其他品牌电视」。

### 5. 测试并配置开机自启

```bash
# 前台试运行
python3 rc_bridge.py

# 确认正常后配置 systemd 用户服务开机自启
mkdir -p ~/.config/systemd/user
cp tv-rc-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tv-rc-bridge.service

# 查看实时日志
journalctl --user -u tv-rc-bridge.service -f
```

---

## 默认按键说明（以创维 `Skyworth_BT_RC86` 为例）

| 遥控器按键 | 遥控器模式（默认） | 鼠标模式 | 电视本体反应 |
| :--- | :--- | :--- | :--- |
| **上 / 下 / 左 / 右** | 方向键（支持长按连发） | 平滑加速鼠标移动 | 无干扰 |
| **确认 (OK)** | `KEY_ENTER` | 鼠标左键（支持拖拽） | 无干扰 |
| **返回** | `KEY_ESC` | 鼠标右键 | 无干扰（不再误退信号源） |
| **主页** | `KEY_LEFTMETA`（回 Bigscreen 主屏） | `KEY_LEFTMETA` | 无干扰 |
| **菜单（短按）** | `KEY_MENU`（应用上下文菜单） | `KEY_MENU` | 无干扰 |
| **菜单（长按 ≥ 0.75s）** | 呼出电视信号源设置弹窗并自动让权 | 同左 | 弹出设置并由遥控器接管 |
| **红色键（长按 ≥ 0.65s）** | 切换 遥控器 ↔ 鼠标模式 | 切换 鼠标 ↔ 遥控器模式 | 无干扰 |
| **音量 / 静音 / 电源 / 信号源 / 便捷面板** | 透传给电视 | 透传给电视 | 100% 原生响应（弹窗自动让权） |

---

## 适配其他品牌安卓电视

1. **开启电视网络 ADB 调试**，在 Linux 端执行 `adb connect <电视IP>:5555`。
2. **查看蓝牙遥控器设备名**：
   ```bash
   adb shell cat /proc/bus/input/devices
   ```
   找到蓝牙遥控器的 `N: Name="..."`，填入 `config.json` 的 `remote_device_name`。
3. **查看 Linux 所在 HDMI 信号源特征**：切换到 Linux HDMI 画面后执行：
   ```bash
   adb shell 'getprop | grep -iE "source|hdmi"; dumpsys window displays | grep -m1 "mCurrentFocus="'
   ```
   将对应的信号源属性与焦点窗口填入 `target_hdmi_source` 和 `target_focus_window`。
4. **学习遥控器键码**：
   ```bash
   python3 rc_bridge.py --learn
   ```
   按遥控器按键即可打印对应的 `EV_KEY` 键名与数字码，填入 `remote_keymap` 或 `command_keymap`（可绑定任意 Shell 命令）。

---

## License

[MIT](./LICENSE)
