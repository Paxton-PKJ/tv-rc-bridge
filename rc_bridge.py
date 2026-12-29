#!/usr/bin/env python3
"""
rc_bridge.py - Android TV Bluetooth Remote -> Linux Wayland/Plasma Bigscreen Bridge

Connects to an Android TV over LAN ADB, monitors the active HDMI source, and forwards
Bluetooth remote events into a real Linux virtual input device (/dev/uinput).

Supports:
  - "grab" mode (recommended): Runs tv_rc_bridge on TV to grab the remote while on the
    Linux HDMI source, intercepting Linux navigation keys while passing Volume/Power/
    Home/Source keys straight back to Android TV via TV /dev/uinput.
  - "readonly" mode (fallback): Uses `adb shell getevent` without needing the C helper.
  - Remote Mode (native Plasma Bigscreen D-pad navigation) & Smooth Mouse Mode toggle.
  - Long-press Menu to inject Menu back to TV (open TV source/picture settings anytime).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

try:
    from evdev import UInput, ecodes
except ImportError:
    print(
        "ERROR: python-evdev is required. Install with:\n"
        "  pip install evdev   (or: sudo pacman -S python-evdev / sudo apt install python3-evdev)",
        file=sys.stderr,
    )
    sys.exit(1)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("tv-rc-bridge")

# Map common Linux KEY_* names to integer codes
def resolve_keycode(key: int | str) -> int:
    if isinstance(key, int):
        return key
    code = getattr(ecodes, key, None)
    if code is None:
        raise ValueError(f"Unknown evdev keycode: {key}")
    return int(code)


def keycode_name(code: int) -> str:
    name = ecodes.KEY.get(code)
    if isinstance(name, list):
        return name[0]
    return name or f"KEY_{code}"


class VirtualRemoteDevice:
    """Linux /dev/uinput virtual combined remote + mouse device (Wayland/KWin native)."""

    def __init__(self, name: str, extra_keys: list[int]) -> None:
        key_caps = {
            ecodes.KEY_UP,
            ecodes.KEY_DOWN,
            ecodes.KEY_LEFT,
            ecodes.KEY_RIGHT,
            ecodes.KEY_ENTER,
            ecodes.KEY_ESC,
            ecodes.KEY_BACK,
            ecodes.KEY_MENU,
            ecodes.KEY_LEFTMETA,
            ecodes.KEY_HOMEPAGE,
            ecodes.KEY_PLAYPAUSE,
            ecodes.KEY_STOPCD,
            ecodes.KEY_NEXTSONG,
            ecodes.KEY_PREVIOUSSONG,
            ecodes.KEY_VOLUMEUP,
            ecodes.KEY_VOLUMEDOWN,
            ecodes.KEY_MUTE,
            ecodes.KEY_PAGEUP,
            ecodes.KEY_PAGEDOWN,
            ecodes.KEY_SPACE,
            ecodes.KEY_TAB,
            ecodes.KEY_LEFTALT,
            ecodes.KEY_LEFTCTRL,
            ecodes.BTN_LEFT,
            ecodes.BTN_RIGHT,
            ecodes.BTN_MIDDLE,
        }
        key_caps.update(extra_keys)

        caps = {
            ecodes.EV_KEY: sorted(key_caps),
            ecodes.EV_REL: [ecodes.REL_X, ecodes.REL_Y, ecodes.REL_WHEEL],
        }
        self.ui = UInput(caps, name=name, version=0x1)
        self._pressed: set[int] = set()
        self._lock = threading.Lock()
        log.info("Created virtual Linux input device: %s", name)

    def send_key(self, code: int, value: int) -> None:
        """value: 1=down, 0=up, 2=repeat."""
        with self._lock:
            if value == 1:
                self._pressed.add(code)
            elif value == 0:
                self._pressed.discard(code)
            self.ui.write(ecodes.EV_KEY, code, value)
            self.ui.syn()

    def tap_key(self, code: int, hold_sec: float = 0.03) -> None:
        self.send_key(code, 1)
        time.sleep(hold_sec)
        self.send_key(code, 0)

    def move_mouse(self, dx: int, dy: int) -> None:
        if dx == 0 and dy == 0:
            return
        with self._lock:
            if dx:
                self.ui.write(ecodes.EV_REL, ecodes.REL_X, dx)
            if dy:
                self.ui.write(ecodes.EV_REL, ecodes.REL_Y, dy)
            self.ui.syn()

    def scroll_wheel(self, delta: int) -> None:
        if delta == 0:
            return
        with self._lock:
            self.ui.write(ecodes.EV_REL, ecodes.REL_WHEEL, delta)
            self.ui.syn()

    def release_all(self) -> None:
        with self._lock:
            if not self._pressed:
                return
            for code in list(self._pressed):
                self.ui.write(ecodes.EV_KEY, code, 0)
            self._pressed.clear()
            self.ui.syn()

    def close(self) -> None:
        self.release_all()
        self.ui.close()


class MouseAccelerator:
    """Background 60Hz smooth cursor movement engine while in mouse mode."""

    def __init__(self, vdev: VirtualRemoteDevice, cfg: dict[str, Any]) -> None:
        self.vdev = vdev
        self.base_speed = float(cfg.get("base_speed", 4.0))
        self.max_speed = float(cfg.get("max_speed", 24.0))
        self.accel_time = float(cfg.get("accel_time_sec", 0.65))
        self.tick_hz = float(cfg.get("tick_hz", 60.0))

        self._lock = threading.Lock()
        self._held: set[int] = set()
        self._hold_start: float = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_direction(self, keycode: int, pressed: bool) -> None:
        with self._lock:
            was_empty = len(self._held) == 0
            if pressed:
                self._held.add(keycode)
                if was_empty:
                    self._hold_start = time.monotonic()
            else:
                self._held.discard(keycode)

    def clear(self) -> None:
        with self._lock:
            self._held.clear()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        dt = 1.0 / self.tick_hz
        rem_x = 0.0
        rem_y = 0.0
        while not self._stop.is_set():
            with self._lock:
                held = set(self._held)
                elapsed = time.monotonic() - self._hold_start if held else 0.0

            if not held:
                rem_x = 0.0
                rem_y = 0.0
                time.sleep(0.02)
                continue

            dx_dir = (1 if ecodes.KEY_RIGHT in held else 0) - (1 if ecodes.KEY_LEFT in held else 0)
            dy_dir = (1 if ecodes.KEY_DOWN in held else 0) - (1 if ecodes.KEY_UP in held else 0)

            progress = min(1.0, elapsed / max(0.05, self.accel_time))
            # Ease-in quadratic acceleration for fine control + fast traversal
            speed = self.base_speed + (self.max_speed - self.base_speed) * (progress * progress)

            rem_x += dx_dir * speed
            rem_y += dy_dir * speed
            ix = int(rem_x)
            iy = int(rem_y)
            rem_x -= ix
            rem_y -= iy

            if ix or iy:
                self.vdev.move_mouse(ix, iy)
            time.sleep(dt)


class TVRemoteBridge:
    def __init__(self, cfg: dict[str, Any], learn_mode: bool = False) -> None:
        self.cfg = cfg
        self.learn_mode = learn_mode
        self.adb_bin = cfg.get("adb_path") or shutil.which("adb") or "adb"
        self.tv_addr = f"{cfg['tv_ip']}:{cfg.get('tv_port', 5555)}"
        self.remote_name = cfg.get("remote_device_name", "Skyworth_BT_RC86")
        self.mode = cfg.get("bridge_mode", "grab")  # "grab" or "readonly"
        self.target_source = str(cfg.get("target_hdmi_source", "10"))
        self.target_focus = cfg.get(
            "target_focus_window",
            "com.skyworth.tv/com.skyworth.tv.activity.SkyTVMainActivity",
        )
        self.poll_interval = float(cfg.get("source_poll_interval_sec", 0.4))
        self.long_press_sec = float(cfg.get("long_press_sec", 0.75))

        # Key mappings
        raw_remote_map = cfg.get("remote_keymap", {})
        self.remote_keymap: dict[int, int] = {
            resolve_keycode(k): resolve_keycode(v) for k, v in raw_remote_map.items()
        }
        self.menu_key = resolve_keycode(cfg.get("menu_key", "KEY_COMPOSE"))
        self.menu_short_key = resolve_keycode(cfg.get("menu_short_key", "KEY_MENU"))
        self.long_press_menu_action = cfg.get("long_press_menu_action", "tv_inject")

        self.mode_toggle_key = resolve_keycode(
            cfg.get("mode_toggle_key", "BTN_TRIGGER_HAPPY38")
        )
        self.mode_toggle_trigger = cfg.get("mode_toggle_trigger", "long")  # "short" or "long"
        self.mode_toggle_long_sec = float(
            cfg.get("mode_toggle_long_sec", self.long_press_sec)
        )

        self.commands: dict[int, str] = {
            resolve_keycode(k): v for k, v in cfg.get("command_keymap", {}).items()
        }

        self.intercept_codes = sorted(
            set(self.remote_keymap.keys())
            | {self.menu_key, self.mode_toggle_key}
            | set(self.commands.keys())
        )

        # Runtime state
        self.stop_event = threading.Event()
        self.on_linux_source = False
        self.mouse_mode = False
        self._state_lock = threading.Lock()
        self._helper_proc: subprocess.Popen[str] | None = None
        self._helper_stdin_lock = threading.Lock()

        # Long-press trackers (keycode -> {"down": float|None, "fired": bool, "timer": Timer|None})
        self._hold_state: dict[int, dict[str, Any]] = {}

        self.vdev: VirtualRemoteDevice | None = None
        self.mouse: MouseAccelerator | None = None
        if not self.learn_mode:
            extra_keys = list(self.remote_keymap.values())
            self.vdev = VirtualRemoteDevice(
                cfg.get("virtual_device_name", "Skyworth BT RC86 Virtual Remote"),
                extra_keys,
            )
            self.mouse = MouseAccelerator(self.vdev, cfg.get("mouse", {}))

    def _notify(self, title: str, body: str) -> None:
        if not self.cfg.get("desktop_notifications", True):
            return
        if shutil.which("notify-send"):
            try:
                subprocess.Popen(
                    ["notify-send", "-a", "TV Remote", "-t", "1800", title, body],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass

    def _adb(self, *args: str, timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.adb_bin, "-s", self.tv_addr, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def ensure_adb_connected(self) -> bool:
        try:
            res = subprocess.run(
                [self.adb_bin, "connect", self.tv_addr],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            out = (res.stdout + res.stderr).strip()
            if "connected" in out.lower():
                chk = self._adb("get-state", timeout=3.0)
                if chk.returncode == 0 and "device" in chk.stdout:
                    return True
        except Exception as e:
            log.debug("ADB connect error: %s", e)
        return False

    def check_is_linux_source(self) -> bool:
        """
        Check HDMI source, focused window, and visible window count.
        When ANY TV overlay/dialog (Quick Panel, Source Settings Dialog, etc.) is open,
        either mCurrentFocus changes OR on-screen window count > 1 -> yields to TV.
        """
        try:
            res = self._adb(
                "shell",
                'getprop third.get.current.source; '
                'dumpsys window displays | grep -m1 "mCurrentFocus="; '
                'dumpsys window windows | grep -c "isOnScreen=true"',
                timeout=2.5,
            )
            if res.returncode != 0:
                return False
            lines = [ln.strip() for ln in res.stdout.splitlines()]
            src = lines[0] if len(lines) > 0 else ""
            focus_line = lines[1] if len(lines) > 1 else ""
            onscreen_cnt = int(lines[2]) if len(lines) > 2 and lines[2].isdigit() else 99
            if src != self.target_source:
                return False
            if self.target_focus and self.target_focus not in focus_line:
                return False
            return onscreen_cnt == 1
        except Exception:
            return False

    def send_helper_cmd(self, cmd: str) -> None:
        with self._helper_stdin_lock:
            proc = self._helper_proc
            if proc and proc.stdin and proc.poll() is None:
                try:
                    proc.stdin.write(cmd + "\n")
                    proc.stdin.flush()
                except OSError:
                    pass

    def _source_monitor_loop(self) -> None:
        while not self.stop_event.is_set():
            active = self.check_is_linux_source()
            with self._state_lock:
                changed = active != self.on_linux_source
                self.on_linux_source = active

            if changed:
                if active:
                    log.info(
                        "TV switched TO Linux HDMI source (%s) -> remote bridge ACTIVE",
                        self.target_source,
                    )
                    if self.mode == "grab":
                        self.send_helper_cmd("GRAB 1")
                else:
                    log.info("TV left Linux HDMI source -> remote bridge PAUSED")
                    if self.mode == "grab":
                        self.send_helper_cmd("GRAB 0")
                    if self.mouse:
                        self.mouse.clear()
                    if self.vdev:
                        self.vdev.release_all()
            self.stop_event.wait(self.poll_interval)

    def _toggle_mouse_mode(self) -> None:
        assert self.vdev is not None and self.mouse is not None
        self.mouse_mode = not self.mouse_mode
        self.mouse.clear()
        self.vdev.release_all()
        mode_label = "鼠标模式" if self.mouse_mode else "遥控器模式"
        log.info("Switched to %s", mode_label)
        self._notify("遥控器模式切换", f"当前：{mode_label}")

    def _on_menu_long_press(self) -> None:
        with self._state_lock:
            st = self._hold_state.get(self.menu_key)
            if not st or st.get("down") is None:
                return
            st["fired"] = True

        action = self.long_press_menu_action
        log.info("Long-press Menu triggered action: %s", action)
        if action == "tv_inject" and self.mode == "grab":
            # Release grab immediately so user can navigate the upcoming TV popup seamlessly
            with self._state_lock:
                self.on_linux_source = False
            self.send_helper_cmd("GRAB 0")
            if self.mouse:
                self.mouse.clear()
            if self.vdev:
                self.vdev.release_all()
            self.send_helper_cmd(f"INJECT {self.menu_key}")
            self._notify("电视菜单", "已呼出电视设置弹窗（控制权已切回电视）")
        elif action == "bigscreen_home" and self.vdev:
            self.vdev.tap_key(ecodes.KEY_LEFTMETA)
        elif isinstance(action, str) and action.startswith("cmd:"):
            self._run_shell_cmd(action[4:].strip())

    def _on_mode_toggle_long_press(self) -> None:
        with self._state_lock:
            st = self._hold_state.get(self.mode_toggle_key)
            if not st or st.get("down") is None:
                return
            st["fired"] = True
        self._toggle_mouse_mode()

    def _handle_hold_key(
        self,
        code: int,
        value: int,
        hold_sec: float,
        on_long: Any,
        on_short: Any,
    ) -> None:
        if value == 1:  # DOWN
            with self._state_lock:
                prev = self._hold_state.get(code)
                if prev and prev.get("timer"):
                    prev["timer"].cancel()
                timer = threading.Timer(hold_sec, on_long)
                timer.daemon = True
                self._hold_state[code] = {
                    "down": time.monotonic(),
                    "fired": False,
                    "timer": timer,
                }
                timer.start()
        elif value == 0:  # UP
            with self._state_lock:
                st = self._hold_state.pop(code, None)
                if st and st.get("timer"):
                    st["timer"].cancel()
                was_long = bool(st and st.get("fired"))
            if not was_long and on_short is not None:
                on_short()

    def _run_shell_cmd(self, command: str) -> None:
        log.info("Running custom command: %s", command)
        try:
            subprocess.Popen(
                command,
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            log.warning("Failed to run command '%s': %s", command, e)

    def handle_remote_key(self, code: int, value: int) -> None:
        """Process a single EV_KEY event from the TV Bluetooth remote."""
        if self.learn_mode:
            state = {0: "UP", 1: "DOWN", 2: "REPEAT"}.get(value, str(value))
            print(f"[LEARN] code={code:<4d} name={keycode_name(code):<18s} state={state}", flush=True)
            return

        with self._state_lock:
            if not self.on_linux_source:
                return

        assert self.vdev is not None and self.mouse is not None

        # 1. Menu key (short -> Linux KEY_MENU, long -> TV source settings popup)
        if code == self.menu_key:
            self._handle_hold_key(
                code,
                value,
                self.long_press_sec,
                on_long=self._on_menu_long_press,
                on_short=lambda: self.vdev.tap_key(self.menu_short_key) if self.vdev else None,
            )
            return

        # 2. Mode toggle key (default: Red key long-press -> Remote <-> Mouse mode)
        if code == self.mode_toggle_key:
            if self.mode_toggle_trigger == "short":
                if value == 1:
                    self._toggle_mouse_mode()
            else:
                self._handle_hold_key(
                    code,
                    value,
                    self.mode_toggle_long_sec,
                    on_long=self._on_mode_toggle_long_press,
                    on_short=None,
                )
            return

        # 2. Custom shell command bindings (trigger on DOWN)
        if code in self.commands:
            if value == 1:
                self._run_shell_cmd(self.commands[code])
            return

        # 3. Mouse simulation mode
        if self.mouse_mode:
            if code in (ecodes.KEY_UP, ecodes.KEY_DOWN, ecodes.KEY_LEFT, ecodes.KEY_RIGHT):
                if value in (0, 1):
                    self.mouse.set_direction(code, value == 1)
                return
            if code == ecodes.KEY_SELECT:
                if value in (0, 1):
                    self.vdev.send_key(ecodes.BTN_LEFT, value)
                return
            if code == ecodes.KEY_BACK:
                if value in (0, 1):
                    self.vdev.send_key(ecodes.BTN_RIGHT, value)
                return
            if code == ecodes.KEY_CHANNELUP and value in (1, 2):
                self.vdev.scroll_wheel(1)
                return
            if code == ecodes.KEY_CHANNELDOWN and value in (1, 2):
                self.vdev.scroll_wheel(-1)
                return

        # 4. Standard Remote / Plasma Bigscreen navigation mode
        mapped = self.remote_keymap.get(code)
        if mapped is not None:
            self.vdev.send_key(mapped, value)

    def _push_tv_helper(self) -> bool:
        local_bin = Path(self.cfg.get("tv_helper_local_path", "./tv/tv_rc_bridge"))
        if not local_bin.is_absolute():
            local_bin = Path(__file__).resolve().parent / local_bin
        if not local_bin.exists():
            log.error(
                "TV helper binary not found at %s.\n"
                "Run ./build_tv_bridge.sh first, or set \"bridge_mode\": \"readonly\" in config.json.",
                local_bin,
            )
            return False

        remote_bin = "/data/local/tmp/tv_rc_bridge"
        res = self._adb("push", str(local_bin), remote_bin, timeout=10.0)
        if res.returncode != 0:
            log.error("Failed to push tv_rc_bridge: %s", res.stderr.strip())
            return False
        self._adb("shell", f"chmod 755 {remote_bin}", timeout=5.0)
        return True

    def _run_grab_session(self) -> None:
        if not self._push_tv_helper():
            time.sleep(5)
            return

        proc = subprocess.Popen(
            [self.adb_bin, "-s", self.tv_addr, "shell", f"/data/local/tmp/tv_rc_bridge {self.remote_name}"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._helper_proc = proc

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self.stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("READY "):
                    log.info("TV helper ready: %s", line)
                    csv = ",".join(str(c) for c in self.intercept_codes)
                    self.send_helper_cmd(f"INTERCEPT {csv}")
                    if self.on_linux_source and not self.learn_mode:
                        self.send_helper_cmd("GRAB 1")
                elif line.startswith("KEY "):
                    parts = line.split()
                    if len(parts) == 3:
                        self.handle_remote_key(int(parts[1]), int(parts[2]))
                elif line.startswith("PASSIVE_KEY ") and self.learn_mode:
                    parts = line.split()
                    if len(parts) == 3:
                        self.handle_remote_key(int(parts[1]), int(parts[2]))
                elif line.startswith("DEV_DISCONNECTED"):
                    log.warning("Bluetooth remote disconnected/asleep; will re-attach...")
                    break
                elif line.startswith("GRAB_ERR"):
                    log.error("TV helper grab failed: %s", line)
        finally:
            self.send_helper_cmd("QUIT")
            self._helper_proc = None
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                proc.kill()

    def _run_readonly_session(self) -> None:
        # Dynamically find eventX for remote_name
        awk_cmd = (
            f'EV=$(awk "/{self.remote_name}/{{f=1}} f && /Handlers=/'
            '{for(i=1;i<=NF;i++) if($i ~ /^event/) print $i; exit}" /proc/bus/input/devices); '
            'if [ -z "$EV" ]; then echo "NO_DEV"; exit 2; fi; '
            'echo "DEV /dev/input/$EV"; exec getevent -l "/dev/input/$EV"'
        )
        proc = subprocess.Popen(
            [self.adb_bin, "-s", self.tv_addr, "shell", awk_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        ev_re = re.compile(r"^EV_KEY\s+(\S+)\s+(DOWN|UP|REPEAT|\d+)")
        val_map = {"UP": 0, "DOWN": 1, "REPEAT": 2}
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self.stop_event.is_set():
                    break
                line = raw_line.strip()
                if line.startswith("DEV "):
                    log.info("Listening (readonly) on %s", line[4:])
                    continue
                if line == "NO_DEV":
                    log.warning("Remote '%s' not found (sleeping?), retrying...", self.remote_name)
                    break
                m = ev_re.match(line)
                if m:
                    key_str, state_str = m.group(1), m.group(2)
                    code = getattr(ecodes, key_str, None)
                    if code is None and key_str.isdigit():
                        code = int(key_str)
                    val = val_map.get(state_str, int(state_str) if state_str.isdigit() else -1)
                    if code is not None and val in (0, 1, 2):
                        self.handle_remote_key(int(code), val)
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                proc.kill()

    def run(self) -> None:
        if not self.learn_mode:
            monitor_thread = threading.Thread(target=self._source_monitor_loop, daemon=True)
            monitor_thread.start()
        else:
            log.info("LEARN MODE active: press keys on your TV remote (Ctrl+C to exit).")

        while not self.stop_event.is_set():
            if not self.ensure_adb_connected():
                log.warning("TV %s unreachable via ADB; retrying in 3s...", self.tv_addr)
                self.stop_event.wait(3.0)
                continue

            if self.mode == "grab" and not self.learn_mode:
                self._run_grab_session()
            else:
                self._run_readonly_session()

            if self.mouse:
                self.mouse.clear()
            if self.vdev:
                self.vdev.release_all()
            if not self.stop_event.is_set():
                self.stop_event.wait(2.0)

    def shutdown(self) -> None:
        self.stop_event.set()
        self.send_helper_cmd("GRAB 0")
        self.send_helper_cmd("QUIT")
        if self.mouse:
            self.mouse.stop()
        if self.vdev:
            self.vdev.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Android TV Bluetooth Remote -> Linux uinput bridge")
    parser.add_argument(
        "-c",
        "--config",
        default=str(Path(__file__).resolve().parent / "config.json"),
        help="Path to config.json",
    )
    parser.add_argument(
        "--learn",
        action="store_true",
        help="Print raw TV remote keycodes without injecting into Linux",
    )
    parser.add_argument(
        "--readonly",
        action="store_true",
        help="Force readonly mode (skip TV C helper)",
    )
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(
            f"ERROR: Config file not found: {cfg_path}\n"
            "Copy config.example.json to config.json and set your TV IP & remote settings.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if args.readonly:
        cfg["bridge_mode"] = "readonly"

    bridge = TVRemoteBridge(cfg, learn_mode=args.learn)

    def _sig_handler(signum: int, _frame: Any) -> None:
        log.info("Received signal %d, shutting down cleanly...", signum)
        bridge.shutdown()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        bridge.run()
    finally:
        bridge.shutdown()


if __name__ == "__main__":
    main()
