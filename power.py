#!/usr/bin/env python3
"""Android Power ADB Manager.

Portable Windows-first launcher. On first run it can install Flask into the
current Python environment and download Google's official Android Platform
Tools into a local, ignored runtime folder when adb is not already available.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
RUNTIME_DIR = APP_DIR / ".adb_power_tools_runtime"
PLATFORM_TOOLS_URL = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"


def _bootstrap_python_dependencies() -> None:
    required = {"flask": "Flask>=3.0,<4"}
    missing = [spec for module, spec in required.items() if importlib.util.find_spec(module) is None]
    if not missing:
        return
    print("Installing required Python package(s): " + ", ".join(missing))
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *missing])
    except subprocess.CalledProcessError as exc:
        raise SystemExit(
            "Automatic dependency installation failed. Open Command Prompt and run:\n"
            f'  "{sys.executable}" -m pip install ' + " ".join(missing)
        ) from exc


def _ensure_adb() -> str:
    existing = shutil.which("adb")
    if existing:
        return existing
    local_adb = RUNTIME_DIR / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
    if local_adb.exists():
        return str(local_adb)
    if os.name != "nt":
        raise SystemExit("adb was not found. Install Android Platform-Tools and add adb to PATH.")
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    archive = RUNTIME_DIR / "platform-tools.zip"
    print("ADB was not found. Downloading Google's official Android Platform-Tools...")
    try:
        with urllib.request.urlopen(PLATFORM_TOOLS_URL, timeout=60) as response, open(archive, "wb") as target:
            shutil.copyfileobj(response, target)
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(RUNTIME_DIR)
    except Exception as exc:
        raise SystemExit(
            "Could not download Android Platform-Tools automatically. Download it from "
            "https://developer.android.com/tools/releases/platform-tools and place adb.exe on PATH.\n"
            f"Details: {exc}"
        ) from exc
    finally:
        archive.unlink(missing_ok=True)
    if not local_adb.exists():
        raise SystemExit("Platform-Tools downloaded, but adb.exe was not found in the archive.")
    return str(local_adb)


_bootstrap_python_dependencies()
ADB_EXE = _ensure_adb()

import os
import re
import shutil
import tempfile
import subprocess
import base64
import json
import time
import threading
import webbrowser
import zipfile
import mimetypes
import struct
from pathlib import PurePosixPath
from typing import List, Dict, Any, Optional
from flask import Flask, jsonify, request, send_file, abort, Response
from werkzeug.utils import secure_filename

DEVICES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "devices.json")
_lock = threading.Lock()

STATE = {
    "active_serial": None,
    "active_label": None,
    "add_device": {
        "running": False,
        "phase": "idle",
        "message": "",
        "result": None,
        "cancel": False,
    },
}

def _set_add_status(phase=None, message=None, result=None):
    with _lock:
        if phase is not None:
            STATE["add_device"]["phase"] = phase
        if message is not None:
            STATE["add_device"]["message"] = message
        if result is not None:
            STATE["add_device"]["result"] = result

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024 * 1024  # 1 GiB APK upload limit


# Low-level ADB Utilities

class ADBError(RuntimeError):
    pass

def _run(cmd: List[str], timeout: int = 30, text: bool = True) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, text=text, check=False, encoding='utf-8', errors='ignore')
    except FileNotFoundError:
        raise ADBError("ADB executable not found. Please ensure Android Platform-Tools 'adb' is in your system PATH.")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, returncode=-1, stdout="", stderr="Command timed out.")
    except OSError as e:
        return subprocess.CompletedProcess(cmd, returncode=-1, stdout="", stderr=f"Failed to run command: {e}")

def _adb_cmd(serial: Optional[str], *args: str) -> List[str]:
    cmd = [ADB_EXE]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    return cmd

def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"

def _ensure_device(serial: Optional[str]) -> None:
    cp = _run(_adb_cmd(serial, "get-state"))
    if cp.returncode != 0 or cp.stdout.strip() != "device":
        devices = devices_list()
        if not devices:
            raise ADBError("No connected Android device found. Connect a device via USB/Wi-Fi with USB Debugging enabled.")
        if serial and serial not in [d["serial"] for d in devices]:
            raise ADBError(f"Device '{serial}' is disconnected or unavailable.")
        if cp.stdout.strip() == "unauthorized":
            raise ADBError("Device unauthorized. Please tap 'Allow USB Debugging' on your phone prompt.")
        raise ADBError(cp.stderr.strip() or cp.stdout.strip() or "Device not ready.")


# Wireless ADB Device Persistence & Management

def load_known_devices():
    with _lock:
        if not os.path.exists(DEVICES_FILE):
            return {}
        try:
            with open(DEVICES_FILE, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}

def save_known_device(ip, nickname=None):
    with _lock:
        data = {}
        if os.path.exists(DEVICES_FILE):
            try:
                with open(DEVICES_FILE, "r") as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                data = {}
        entry = data.get(ip, {})
        entry["ip"] = ip
        entry["nickname"] = nickname or entry.get("nickname") or ip
        entry["last_seen"] = time.time()
        data[ip] = entry
        with open(DEVICES_FILE, "w") as f:
            json.dump(data, f, indent=2)
        return data

def forget_device(ip):
    with _lock:
        if not os.path.exists(DEVICES_FILE):
            return {}
        try:
            with open(DEVICES_FILE, "r") as f:
                data = json.load(f)
            data.pop(ip, None)
            with open(DEVICES_FILE, "w") as f:
                json.dump(data, f, indent=2)
            return data
        except (json.JSONDecodeError, OSError):
            return {}

def try_reconnect_known_devices(timeout_each=2):
    known = load_known_devices()
    cp = _run([ADB_EXE, "devices", "-l"])
    already_live_ips = set()
    if cp.returncode == 0:
        for line in cp.stdout.strip().splitlines()[1:]:
            parts = line.split()
            if parts and bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", parts[0])):
                already_live_ips.add(parts[0].split(":")[0])

    to_try = [ip for ip in known if ip not in already_live_ips]
    if not to_try:
        return

    threads = []
    for ip in to_try:
        t = threading.Thread(
            target=_run,
            args=([ADB_EXE, "connect", f"{ip}:5555"],),
            kwargs={"timeout": timeout_each},
            daemon=True,
        )
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=timeout_each + 1)

def get_device_wifi_ip(serial):
    # Preferred: routing table source IP.
    cp = _run(_adb_cmd(serial, "shell", "ip route"), timeout=10)
    if cp.returncode == 0:
        matches = re.findall(r"src\s+(\d{1,3}(?:\.\d{1,3}){3})", cp.stdout)
        matches = [ip for ip in matches if not ip.startswith("127.")]
        if matches:
            return matches[-1]

    # Fallback 1: interface address.
    iface_cmds = [
        "ip addr show wlan0",
        "ifconfig wlan0",
        "ip addr show",
        "ifconfig",
    ]

    for cmd in iface_cmds:
        cp = _run(_adb_cmd(serial, "shell", cmd), timeout=10)
        if cp.returncode == 0 and cp.stdout:
            matches = re.findall(r"inet\s+(\d{1,3}(?:\.\d{1,3}){3})", cp.stdout)
            matches = [ip for ip in matches if not ip.startswith("127.")]
            if matches:
                return matches[0]

    # Fallback 2: Android settings/properties.
    prop_cmds = [
        "settings get global wifi_ip_address",
        "getprop dhcp.wlan0.ipaddress",
    ]

    for cmd in prop_cmds:
        cp = _run(_adb_cmd(serial, "shell", cmd), timeout=5)
        ip = cp.stdout.strip()
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip or "") and not ip.startswith("127."):
            return ip

    return None

def setup_wireless_for_usb_device(serial, nickname=None, on_status=None):
    def status(msg):
        if on_status:
            on_status(msg)

    status("Switching device to TCP/IP mode (port 5555)...")
    cp = _run(_adb_cmd(serial, "tcpip", "5555"), timeout=10)
    if cp.returncode != 0:
        return {"ok": False, "ip": None, "error": f"adb tcpip 5555 failed: {cp.stderr or cp.stdout}"}

    time.sleep(1.5)
    status("Reading device Wi-Fi IP address...")
    ip = None
    for _ in range(5):
        ip = get_device_wifi_ip(serial)
        if ip:
            break
        time.sleep(1)
    if not ip:
        return {"ok": False, "ip": None, "error": "Could not obtain device IP (ensure phone is connected to Wi-Fi)."}

    status(f"Connecting wirelessly to {ip}:5555 ...")
    for attempt in range(3):
        cp = _run([ADB_EXE, "connect", f"{ip}:5555"], timeout=8)
        combined = (cp.stdout + cp.stderr).lower()
        if (
            "connected to" in combined
            or "already connected" in combined
        ) and "unable" not in combined and "failed" not in combined:
            break
        time.sleep(1)
    else:
        return {"ok": False, "ip": ip, "error": f"Could not connect wirelessly: {cp.stdout or cp.stderr}"}

    save_known_device(ip, nickname=nickname)
    status("Connected successfully!")
    return {"ok": True, "ip": ip, "error": None}

def devices_list() -> List[Dict[str, Any]]:
    cp = _run([ADB_EXE, "devices", "-l"])
    if cp.returncode != 0:
        raise ADBError(cp.stderr.strip() or "Failed to list ADB devices.")
    out = cp.stdout.strip().splitlines()[1:]
    res = []
    known = load_known_devices()
    for line in out:
        if not line.strip():
            continue
        parts = line.split()
        serial = parts[0]
        state = parts[1] if len(parts) > 1 else "unknown"
        model = None
        for p in parts[2:]:
            if p.startswith("model:"):
                model = p.split(":", 1)[1]
        
        is_wireless = bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial))
        entry = {
            "serial": serial, 
            "state": state, 
            "model": model or "",
            "is_wireless": is_wireless
        }
        if is_wireless:
            ip = serial.split(":")[0]
            nick = known.get(ip, {}).get("nickname")
            entry["nickname"] = nick or ip
        else:
            entry["nickname"] = model or serial
            
        res.append(entry)
    return res


# App & Package Manager Functions

def get_installed_apps(serial: Optional[str]) -> List[Dict[str, Any]]:
    """Fetch installed packages with labels, types (system vs user), disabled status, and APK path."""
    _ensure_device(serial)
    
    # Get user / third-party apps (-3)
    cp_user = _run(_adb_cmd(serial, "shell", "pm list packages -3 -f"))
    user_pkgs = set()
    user_paths = {}
    if cp_user.returncode == 0:
        for line in cp_user.stdout.splitlines():
            if line.startswith("package:"):
                parts = line[8:].rsplit("=", 1)
                if len(parts) == 2:
                    user_paths[parts[1].strip()] = parts[0].strip()
                    user_pkgs.add(parts[1].strip())
                    
    # Get disabled packages (-d)
    cp_disabled = _run(_adb_cmd(serial, "shell", "pm list packages -d"))
    disabled_pkgs = set()
    if cp_disabled.returncode == 0:
        for line in cp_disabled.stdout.splitlines():
            if line.startswith("package:"):
                disabled_pkgs.add(line[8:].strip())

    # Get all packages (-f)
    cp_all = _run(_adb_cmd(serial, "shell", "pm list packages -f"))
    if cp_all.returncode != 0:
        raise ADBError("Failed to list packages via ADB.")

    apps = []
    for line in cp_all.stdout.splitlines():
        if not line.startswith("package:"):
            continue
        parts = line[8:].rsplit("=", 1)
        if len(parts) != 2:
            continue
        apk_path = parts[0].strip()
        pkg_name = parts[1].strip()

        is_system = pkg_name not in user_pkgs
        is_disabled = pkg_name in disabled_pkgs

        # Friendly label fallback generator
        clean_name = pkg_name.split(".")[-1].replace("_", " ").title()
        if len(pkg_name.split(".")) > 1 and clean_name in ("App", "Android", "Mobile", "Service"):
            clean_name = pkg_name.split(".")[-2].replace("_", " ").title() + " " + clean_name

        apps.append({
            "package": pkg_name,
            "label": clean_name,
            "apk_path": apk_path,
            "is_system": is_system,
            "category": "system" if is_system else "user",
            "is_disabled": is_disabled,
        })

    # Sort apps alphabetically by label/package
    apps.sort(key=lambda x: (x["category"], x["label"].lower()))
    return apps


# Instant Debloat Preset Packages & Logic

INSTANT_DEBLOAT_PACKAGES = [
    # --- Facebook/Meta (all brands) ---
    "com.facebook.appmanager",
    "com.facebook.services",
    "com.facebook.system",
    "com.facebook.katana",

    # --- Oppo/Realme/ColorOS - safe ---
    "com.heytap.pictorial",
    "com.heytap.market",
    "com.google.videos",
    "com.google.android.videos",
    "com.google.android.apps.tachyon",
    "com.heytap.browser",
    "com.heytap.themestore",
    "com.heytap.cloud",
    "com.heytap.habit.analysis",
    "com.heytap.usercenter",
    "com.finshell.fin",
    "com.oppo.book",
    "com.oppo.music",
    "com.oppo.usercenter.line",
    "com.oppo.quicksearchbox",
    "com.nearme.gamecenter",
    "com.nearme.statistics.rom",
    "com.nearme.atlas",
    "com.oplus.logkit",
    "com.oplus.commercialservice",
    "com.oplus.intelligent",
    "com.oppo.gallery",
    "com.coloros.gallery3d",
    "com.coloros.childrenspace",
    "com.heytap.mcs",
    "com.heytap.openid",
    "com.oppoex.afterservice",
    "com.oplus.phoneactivation",
    "com.oppo.operationManual",
    "android.autoinstalls.config.oppo",
    "com.sprd.logmanager",
    "com.google.android.marvin.talkback",
    "com.google.android.printservice.recommendation",

    # --- Xiaomi/Redmi/MIUI/HyperOS - safe ---
    "com.miui.analytics",
    "com.miui.daemon",
    "com.miui.msa.global",
    "com.miui.hybrid",
    "com.miui.hybrid.accessory",
    "com.miui.android.fashiongallery",
    "com.miui.vsimcore",
    "com.miui.bugreport",
    "com.miui.yellowpage",
    "com.miui.translation.kingsoft",
    "com.mi.webkit.core",
    "com.miui.analytics",
    "com.miui.daemon",
    "com.nearme.statistics.rom",
    "com.heytap.habit.analysis",
    "com.oplus.logkit",
    "com.oplus.crashbox",
    "com.att.myatt",
    "com.vzw.hss.myverizon",
    "com.sprint.ce.updater",
    "com.tmobile.pr.mytmobile",

    # --- Samsung/OneUI - safe ---
    "com.samsung.android.bixby.agent",
    "com.samsung.android.bixby.wakeup",
    "com.samsung.android.app.spage",
    "com.samsung.android.game.gamehome",
    "com.samsung.android.game.gametools",
    "com.samsung.android.mateagent",
    "com.samsung.android.aremoji",
    "com.samsung.android.arzone",
    "com.samsung.android.rubin.app",
    "com.samsung.android.app.tips",
    "com.samsung.android.visionintelligence",
    "com.samsung.android.bixbyvision.framework",
    "com.samsung.android.game.gos",
    "com.samsung.android.app.sbrowser",
    "com.samsung.android.app.routines",
    "com.samsung.android.oneconnect",
    "com.samsung.android.tvplus",
    "com.samsung.android.calendar",
    "com.samsung.android.app.notes",
    "com.samsung.android.app.watchmanager",
    "com.sec.android.app.shealth",
    "com.sec.android.easyMover",
    "com.samsung.android.kidsinstaller",
    "com.samsung.android.kidsmode",

    # --- Google/general partner - safe ---
    "com.google.android.adservices.api",
    "com.google.android.apps.wellbeing",
    "com.google.android.feedback",
    "com.google.android.videos",
    "com.google.android.apps.youtube.music",
    "com.google.android.safetycore",
    "com.google.android.partnersetup",
    "com.android.email.partnerprovider.lite",
    "com.android.email.partnerprovider",
    "com.android.bips",
    "com.google.android.projection.gearhead",
    "com.google.android.apps.subscriptions.red",
    "com.google.android.healthconnect.controller",
    "com.google.android.apps.magazines",
    "com.google.android.apps.podcasts",
    "com.google.android.videos",
    "com.facebook.katana",
    "com.facebook.orca",
    "com.instagram.android",
    "com.microsoft.skydrive",     
    "com.microsoft.office.officehub",
    "com.microsoft.appmanager",
    "com.microsoft.emmx",          
    "com.netflix.mediaclient",
    "com.linkedin.android",
    "com.booking",
    "com.booking.hotelbooking",
    "com.heytap.synergy",
    "com.heytap.health",
    "com.heytap.speechassist",
    "com.heytap.accessory",
    "com.heytap.smarthome",
    "com.oplus.games",
    "com.oplus.gameservice",
    "com.oplus.crashbox",
    "com.oplus.synergy",
    "com.coloros.video",
    "com.coloros.musiclink",
    "com.coloros.assistantscreen",
    "com.coloros.operationtips",
    "com.oppo.community",
    "com.oppo.news",
    "com.oppo.reader",
    "com.xiaomi.joyose",
    "com.xiaomi.midrop",
    "com.miui.player",
    "com.miui.videoplayer",
    "com.miui.weather2",
    "com.miui.notes",
    "com.miui.cleanmaster",
    "com.miui.miservice",
    "com.xiaomi.glgm",
    "com.xiaomi.payment",
    "com.android.egg",
    "com.android.printspooler",
    "com.android.bookmarkprovider",
    "com.android.dreams.basic",
    "com.android.wallpaper.livepicker",
    "com.android.wallpapercropper"
]

def _get_package_statuses(serial: Optional[str]) -> Dict[str, str]:
    """Returns a dict mapping pkg -> status ('installed', 'disabled', or 'absent')."""
    _ensure_device(serial)

    cp_disabled = _run(_adb_cmd(serial, "shell", "pm list packages -d"))
    disabled_pkgs = set()
    if cp_disabled.returncode == 0:
        for line in cp_disabled.stdout.splitlines():
            if line.startswith("package:"):
                disabled_pkgs.add(line[8:].strip())

    cp_all = _run(_adb_cmd(serial, "shell", "pm list packages"))
    all_pkgs = set()
    if cp_all.returncode == 0:
        for line in cp_all.stdout.splitlines():
            if line.startswith("package:"):
                all_pkgs.add(line[8:].strip())

    status = {}
    for pkg in all_pkgs:
        if pkg in disabled_pkgs:
            status[pkg] = "disabled"
        else:
            status[pkg] = "installed"
    return status

def run_instant_debloat(serial: Optional[str], packages: Optional[List[str]] = None) -> Dict[str, Any]:
    """Autonomous debloat with verification and retry pass."""
    _ensure_device(serial)
    target_pkgs = list(dict.fromkeys(packages if (packages and isinstance(packages, list)) else INSTANT_DEBLOAT_PACKAGES))

    statuses = _get_package_statuses(serial)
    active_pkgs = [p for p in target_pkgs if statuses.get(p) == "installed"]
    already_clean = [p for p in target_pkgs if statuses.get(p, "absent") in ("absent", "disabled")]

    if not active_pkgs:
        return {
            "ok": True,
            "all_clean": True,
            "successful": [],
            "failed": [],
            "already_clean": already_clean,
            "retried": [],
            "message": "All specified bloatware packages are already uninstalled or disabled! Reboot recommended."
        }

    # Pass 1: Attempt uninstall & disable-user
    for pkg in active_pkgs:
        cp = _run(_adb_cmd(serial, "shell", f"pm uninstall --user 0 {_shell_quote(pkg)}"))
        if cp.returncode != 0:
            _run(_adb_cmd(serial, "shell", f"pm disable-user --user 0 {_shell_quote(pkg)}"))

    # Pass 1 Verification
    statuses_v1 = _get_package_statuses(serial)
    failed_pass1 = [p for p in active_pkgs if statuses_v1.get(p) == "installed"]

    # Automatic Retry Pass for failed packages
    retried = []
    if failed_pass1:
        retried = list(failed_pass1)
        for pkg in failed_pass1:
            _run(_adb_cmd(serial, "shell", f"pm uninstall --user 0 {_shell_quote(pkg)}"))
            _run(_adb_cmd(serial, "shell", f"pm disable-user --user 0 {_shell_quote(pkg)}"))

    # Final Verification
    final_statuses = _get_package_statuses(serial)
    failed_final = [p for p in active_pkgs if final_statuses.get(p) == "installed"]
    successful = [p for p in active_pkgs if p not in failed_final]

    all_clean = len(failed_final) == 0
    if all_clean:
        msg = f"Good! All {len(active_pkgs)} bloatware package(s) were successfully uninstalled/disabled. Reboot recommended."
    else:
        msg = f"Debloat completed. {len(successful)} package(s) uninstalled/disabled, but {len(failed_final)} package(s) could not be uninstalled after retry."

    return {
        "ok": True,
        "all_clean": all_clean,
        "successful": successful,
        "failed": failed_final,
        "already_clean": already_clean,
        "retried": retried,
        "message": msg
    }


# Cache & Memory Booster

def trim_all_cache(serial: Optional[str]) -> Dict[str, Any]:
    _ensure_device(serial)

    details = []
    any_effect = False
    success_trims = []
    failed_trims = []

    trim_attempts = [
        ("pm trim-caches 999999999999999", "pm trim-caches bytes"),
        ("cmd package trim-caches 999999999999999", "cmd package trim-caches bytes"),
        ("pm trim-caches 999999G", "pm trim-caches GB"),
        ("cmd package trim-caches 999999G", "cmd package trim-caches GB"),
    ]

    for cmd_str, label in trim_attempts:
        cp = _run(_adb_cmd(serial, "shell", cmd_str), timeout=30)
        out = (cp.stdout + cp.stderr).strip()
        low = out.lower()

        bad = (
            cp.returncode != 0
            or "error" in low
            or "exception" in low
            or "unknown command" in low
            or "invalid" in low
            or "failed" in low
            or "permission denied" in low
        )

        if not bad:
            success_trims.append(label)
            any_effect = True
        else:
            failed_trims.append(f"`{label}`: {out or 'no output'}")

    if success_trims:
        details.append("Cache trim executed via: " + ", ".join(success_trims) + ".")
    else:
        details.append("Cache trim did not confirm success on this device/Android version.")
        details.extend(failed_trims[:2])

    # Best-effort cleanup of world-accessible external cache dirs.
    # Android 10+/11+ scoped storage may block many of these. That is expected.
    cp2 = _run(
        _adb_cmd(
            serial,
            "shell",
            "rm -rf /sdcard/Android/data/*/cache/* "
            "/sdcard/Android/data/*/code_cache/* "
            "/sdcard/Android/media/*/cache/* "
            "2>/dev/null || true",
        ),
        timeout=45,
    )

    leftover = (cp2.stdout + cp2.stderr).strip()
    if "Permission denied" in leftover or "Read-only" in leftover:
        details.append(
            "Some app-private cache folders are protected by scoped storage and were skipped (expected on Android 10+)."
        )
    else:
        details.append("External cache folders cleaned where permitted.")

    # Kill background apps to free RAM.
    # `am kill-all` is faster and more reliable than looping every package.
    cp_kill = _run(_adb_cmd(serial, "shell", "am kill-all"), timeout=15)
    kill_out = (cp_kill.stdout + cp_kill.stderr).lower()

    if cp_kill.returncode == 0 and "error" not in kill_out and "unknown command" not in kill_out:
        details.append("Background apps killed via `am kill-all`.")
        any_effect = True
    else:
        # Fallback: kill backgrounded third-party apps individually.
        cp_pkgs = _run(_adb_cmd(serial, "shell", "pm list packages -3"), timeout=15)
        killed = 0

        if cp_pkgs.returncode == 0:
            for line in cp_pkgs.stdout.splitlines():
                if line.startswith("package:"):
                    pkg = line[8:].strip()
                    cp_pkg_kill = _run(
                        _adb_cmd(serial, "shell", f"am kill {_shell_quote(pkg)}"),
                        timeout=5,
                    )
                    if cp_pkg_kill.returncode == 0:
                        killed += 1

        if killed:
            details.append(f"Stopped {killed} backgrounded user app(s) to free RAM.")
            any_effect = True
        else:
            details.append("Background app kill was restricted by the device.")

    message = (
        "Memory & cache boost complete."
        if any_effect
        else "Boost ran, but the device restricted most cache operations (normal on newer Android without root)."
    )

    return {
        "ok": True,
        "message": message,
        "details": details,
    }


# Junk File Cleaner

def scan_junk_files(serial: Optional[str]) -> Dict[str, Any]:
    """Scan device for junk files, thumbnails, logs, temporary files, and accessible app caches."""
    _ensure_device(serial)

    cmd = (
        "find /sdcard/ -maxdepth 4 -type f -name '*.tmp' 2>/dev/null; "
        "find /sdcard/ -maxdepth 4 -type f -name '*.log' 2>/dev/null; "
        "find /sdcard/ -maxdepth 4 -type f -name '*.bak' 2>/dev/null; "
        "find /sdcard/DCIM/.thumbnails -type f 2>/dev/null; "
        "find /sdcard/Pictures/.thumbnails -type f 2>/dev/null; "
        "find /sdcard/Android/data/*/cache -type f 2>/dev/null; "
        "find /sdcard/Android/media/*/cache -type f 2>/dev/null"
    )

    cp = _run(_adb_cmd(serial, "shell", cmd), timeout=60)

    junk_items = []
    total_bytes = 0

    if cp.returncode == 0 and cp.stdout.strip():
        for path in cp.stdout.strip().splitlines()[:300]:
            path = path.strip()
            if path:
                junk_items.append({"path": path})

    # Estimate size from common junk/cache locations.
    cp_du = _run(
        _adb_cmd(
            serial,
            "shell",
            "du -sk /sdcard/DCIM/.thumbnails /sdcard/Pictures/.thumbnails "
            "/sdcard/Android/data/*/cache /sdcard/Android/media/*/cache 2>/dev/null",
        ),
        timeout=30,
    )

    if cp_du.returncode == 0 and cp_du.stdout.strip():
        for line in cp_du.stdout.strip().splitlines():
            parts = line.split()
            if parts and parts[0].isdigit():
                total_bytes += int(parts[0]) * 1024

    return {
        "ok": True,
        "count": len(junk_items),
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "items": junk_items[:80],
    }

def clean_junk_files(serial: Optional[str]) -> Dict[str, Any]:
    """Clean junk files and caches accessible to ADB shell."""
    _ensure_device(serial)

    clean_cmd = (
        "rm -rf /sdcard/DCIM/.thumbnails/* 2>/dev/null; "
        "rm -rf /sdcard/Pictures/.thumbnails/* 2>/dev/null; "
        r"find /sdcard/ -maxdepth 4 -type f -name '*.tmp' -exec rm -f {} \; 2>/dev/null; "
        r"find /sdcard/ -maxdepth 4 -type f -name '*.log' -exec rm -f {} \; 2>/dev/null; "
        r"find /sdcard/ -maxdepth 4 -type f -name '*.bak' -exec rm -f {} \; 2>/dev/null; "
        "rm -rf /sdcard/Android/data/*/cache/* /sdcard/Android/data/*/code_cache/* /sdcard/Android/media/*/cache/* 2>/dev/null; "
        "exit 0"
    )

    cp = _run(_adb_cmd(serial, "shell", clean_cmd), timeout=90)
    out = (cp.stdout + cp.stderr).strip()

    warnings = []
    if "Permission denied" in out or "Read-only" in out:
        warnings.append("Some protected folders were skipped due to Android scoped storage.")

    message = "Junk files and thumbnail cache cleaned successfully!"
    if warnings:
        message = "Junk clean finished, but some protected folders were skipped."

    return {
        "ok": True,
        "message": message,
        "warnings": warnings,
    }


# System & Hardware Info

def get_system_info(serial: Optional[str]) -> Dict[str, Any]:
    """Fetch RAM usage, Battery statistics, CPU info, and Animation scales."""
    _ensure_device(serial)
    
    info = {
        "battery_level": "Unknown",
        "battery_status": "Unknown",
        "battery_temp": "Unknown",
        "ram_used_mb": 0,
        "ram_total_mb": 0,
        "ram_percent": 0,
        "anim_scale": "1.0",
        "model": "Android Device",
        "storage_used_gb": 0,
        "storage_total_gb": 0,
        "storage_percent": 0,
    }

    # Battery stats
    cp_bat = _run(_adb_cmd(serial, "shell", "dumpsys battery"))
    if cp_bat.returncode == 0:
        for line in cp_bat.stdout.splitlines():
            line = line.strip()
            if line.startswith("level:"):
                info["battery_level"] = line.split(":", 1)[1].strip() + "%"
            elif line.startswith("status:"):
                st = line.split(":", 1)[1].strip()
                info["battery_status"] = "Charging" if st == "2" else ("Full" if st == "5" else "Discharging")
            elif line.startswith("temperature:"):
                try:
                    t = float(line.split(":", 1)[1].strip()) / 10.0
                    info["battery_temp"] = f"{t:.1f}°C"
                except ValueError:
                    pass

    cp_mem = _run(_adb_cmd(serial, "shell", "cat /proc/meminfo 2>/dev/null || dumpsys meminfo"))
    if cp_mem.returncode == 0:
        mem_total = 0
        mem_free = 0
        mem_avail = 0

        has_proc_format = "MemTotal:" in cp_mem.stdout

        if has_proc_format:
            for line in cp_mem.stdout.splitlines():
                parts = line.split()
                if "MemTotal:" in line and len(parts) >= 2:
                    mem_total = int(parts[1])
                elif "MemAvailable:" in line and len(parts) >= 2:
                    mem_avail = int(parts[1])
                elif "MemFree:" in line and len(parts) >= 2:
                    mem_free = int(parts[1])
        else:
            total_m = re.search(r"Total RAM:\s*([\d,]+)K", cp_mem.stdout)
            free_m = re.search(r"Free RAM:\s*([\d,]+)K", cp_mem.stdout)
            used_m = re.search(r"Used RAM:\s*([\d,]+)K", cp_mem.stdout)
            if total_m:
                mem_total = int(total_m.group(1).replace(",", ""))
            if free_m:
                mem_free = int(free_m.group(1).replace(",", ""))
                mem_avail = mem_free
            elif used_m and mem_total:
                mem_free = mem_total - int(used_m.group(1).replace(",", ""))
                mem_avail = mem_free

        if mem_total > 0:
            avail = mem_avail if mem_avail > 0 else mem_free
            used = mem_total - avail
            info["ram_total_mb"] = round(mem_total / 1024)
            info["ram_used_mb"] = round(used / 1024)
            info["ram_percent"] = round((used / mem_total) * 100, 1)

    # Window animation scale
    cp_anim = _run(_adb_cmd(serial, "shell", "settings get global window_animation_scale"))
    if cp_anim.returncode == 0 and cp_anim.stdout.strip():
        info["anim_scale"] = cp_anim.stdout.strip()

    # Storage stats (internal shared storage, doesn't need root)
    cp_df = _run(_adb_cmd(serial, "shell", "df -k /sdcard 2>/dev/null || df /sdcard"))
    if cp_df.returncode == 0 and cp_df.stdout.strip():
        lines = [l for l in cp_df.stdout.strip().splitlines() if l.strip()]
        if len(lines) >= 2:
            parts = lines[-1].split()

            nums = []
            for p in parts:
                p_clean = p.replace(",", "")
                if p_clean.isdigit():
                    nums.append(int(p_clean))

            try:
                if len(nums) >= 3:
                    total_k, used_k, avail_k = nums[0], nums[1], nums[2]
                elif len(nums) == 2:
                    total_k, avail_k = nums[0], nums[1]
                    used_k = max(total_k - avail_k, 0)
                else:
                    total_k = used_k = 0

                if total_k > 0:
                    info["storage_total_gb"] = round(total_k / (1024 * 1024), 1)
                    info["storage_used_gb"] = round(used_k / (1024 * 1024), 1)
                    info["storage_percent"] = round((used_k / total_k) * 100, 1)
            except Exception:
                pass

    return info


# Flask API Routes

@app.route("/")
def index():
    return HTML_TEMPLATE

@app.route("/api/state")
def api_state():
    try:
        try_reconnect_known_devices(timeout_each=2)
        live = [d for d in devices_list() if d["state"] == "device"]
    except ADBError as e:
        return jsonify({
            "live_devices": [],
            "active_serial": None,
            "active_label": None,
            "needs_selection": False,
            "no_device": True,
            "error": str(e),
        })

    with _lock:
        active = STATE["active_serial"]
        if active and not any(d["serial"] == active for d in live):
            STATE["active_serial"] = None
            STATE["active_label"] = None
            active = None

        if not active and len(live) == 1:
            STATE["active_serial"] = live[0]["serial"]
            STATE["active_label"] = live[0]["nickname"]
            active = live[0]["serial"]

        return jsonify({
            "live_devices": live,
            "active_serial": active,
            "active_label": STATE["active_label"],
            "needs_selection": active is None and len(live) > 1,
            "no_device": len(live) == 0,
        })

@app.route("/api/select_device", methods=["POST"])
def api_select_device():
    data = request.get_json(force=True, silent=True) or {}
    serial = data.get("serial")
    live = [d for d in devices_list() if d["state"] == "device"]
    match = next((d for d in live if d["serial"] == serial), None)
    if not match:
        return jsonify({"ok": False, "error": "Selected device is offline."}), 400
    with _lock:
        STATE["active_serial"] = serial
        STATE["active_label"] = match["nickname"]
    return jsonify({"ok": True})

@app.route("/api/apps")
def api_apps():
    serial = request.args.get("serial")
    try:
        apps = get_installed_apps(serial)
        return jsonify({"ok": True, "apps": apps, "total": len(apps)})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/app_action", methods=["POST"])
def api_app_action():
    data = request.get_json(force=True, silent=True) or {}
    action = data.get("action")
    pkg = data.get("package")
    serial = data.get("serial")

    if not action or not pkg:
        return jsonify({"ok": False, "error": "Missing package or action."}), 400

    try:
        _ensure_device(serial)
        if action == "uninstall":
            # Reversible per-user removal; avoids globally uninstalling the package.
            cp = _run(_adb_cmd(serial, "shell", f"pm uninstall --user 0 {_shell_quote(pkg)}"))
            if cp.returncode != 0:
                raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to uninstall {pkg}")
            return jsonify({"ok": True, "message": f"Uninstalled {pkg} successfully!"})

        elif action == "disable":
            cp = _run(_adb_cmd(serial, "shell", f"pm disable-user --user 0 {_shell_quote(pkg)}"))
            if cp.returncode != 0:
                raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to disable {pkg}")
            return jsonify({"ok": True, "message": f"Disabled {pkg}"})

        elif action == "enable":
            cp = _run(_adb_cmd(serial, "shell", f"pm enable {_shell_quote(pkg)}"))
            if cp.returncode != 0:
                raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to enable {pkg}")
            return jsonify({"ok": True, "message": f"Enabled {pkg}"})

        elif action == "clear_data":
            cp = _run(_adb_cmd(serial, "shell", f"pm clear {_shell_quote(pkg)}"))
            if cp.returncode != 0:
                raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to clear data for {pkg}")
            return jsonify({"ok": True, "message": f"Cleared data and cache for {pkg}"})

        elif action == "force_stop":
            cp = _run(_adb_cmd(serial, "shell", f"am force-stop {_shell_quote(pkg)}"))
            if cp.returncode != 0:
                raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to force-stop {pkg}")
            return jsonify({"ok": True, "message": f"Force-stopped {pkg}"})

        else:
            return jsonify({"ok": False, "error": f"Unknown action: {action}"}), 400

    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/apps_bulk_action", methods=["POST"])
def api_apps_bulk_action():
    data = request.get_json(force=True, silent=True) or {}
    action = data.get("action")
    packages = data.get("packages", [])
    serial = data.get("serial")

    if not action or not packages:
        return jsonify({"ok": False, "error": "No packages or action specified."}), 400

    success_count = 0
    errors = []

    try:
        _ensure_device(serial)
        for pkg in packages:
            try:
                if action == "uninstall":
                    cp = _run(_adb_cmd(serial, "shell", f"pm uninstall --user 0 {_shell_quote(pkg)}"))
                    if cp.returncode == 0:
                        success_count += 1
                    else:
                        errors.append(f"{pkg}: {cp.stderr.strip() or cp.stdout.strip()}")

                elif action == "clear_data":
                    cp = _run(_adb_cmd(serial, "shell", f"pm clear {_shell_quote(pkg)}"))
                    if cp.returncode == 0:
                        success_count += 1
                    else:
                        errors.append(f"{pkg}: {cp.stderr.strip()}")

                elif action == "disable":
                    cp = _run(_adb_cmd(serial, "shell", f"pm disable-user --user 0 {_shell_quote(pkg)}"))
                    if cp.returncode == 0:
                        success_count += 1
                    else:
                        errors.append(f"{pkg}: {cp.stderr.strip()}")

                elif action == "enable":
                    cp = _run(_adb_cmd(serial, "shell", f"pm enable {_shell_quote(pkg)}"))
                    if cp.returncode == 0:
                        success_count += 1
                    else:
                        errors.append(f"{pkg}: {cp.stderr.strip()}")

                elif action == "force_stop":
                    cp = _run(_adb_cmd(serial, "shell", f"am force-stop {_shell_quote(pkg)}"))
                    if cp.returncode == 0:
                        success_count += 1
                    else:
                        errors.append(f"{pkg}: {cp.stderr.strip()}")
            except Exception as ex:
                errors.append(f"{pkg}: {str(ex)}")

        return jsonify({
            "ok": True,
            "processed": success_count,
            "total": len(packages),
            "errors": errors
        })

    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/instant_debloat", methods=["POST"])
def api_instant_debloat():
    data = request.get_json(force=True, silent=True) or {}
    serial = data.get("serial")
    custom_packages = data.get("packages")
    try:
        res = run_instant_debloat(serial, custom_packages)
        return jsonify(res)
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/trim_cache", methods=["POST"])
def api_trim_cache():
    serial = request.args.get("serial") or (request.get_json(silent=True) or {}).get("serial")
    try:
        res = trim_all_cache(serial)
        return jsonify(res)
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/install_apk", methods=["POST"])
def api_install_apk():
    serial = request.args.get("serial") or request.form.get("serial")
    if "apk" not in request.files:
        return jsonify({"ok": False, "error": "No APK file uploaded."}), 400
    
    file = request.files["apk"]
    if not file or not file.filename.endswith(".apk"):
        return jsonify({"ok": False, "error": "Invalid file type. Please upload a .apk file."}), 400

    tmpdir = tempfile.mkdtemp(prefix="apk_inst_")
    safe_name = secure_filename(file.filename) or "upload.apk"
    local_path = os.path.join(tmpdir, safe_name)

    try:
        file.save(local_path)
        _ensure_device(serial)
        # Install APK with replace (-r) and grant permissions (-g) flags
        cp = _run(_adb_cmd(serial, "install", "-r", "-g", local_path), timeout=180)
        out = cp.stdout + cp.stderr
        if cp.returncode == 0 and "Success" in out:
            return jsonify({"ok": True, "message": f"Successfully installed '{file.filename}'!"})
        else:
            return jsonify({"ok": False, "error": f"Installation failed: {out.strip()}"}), 400
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

@app.route("/api/power_action", methods=["POST"])
def api_power_action():
    data = request.get_json(force=True, silent=True) or {}
    action = data.get("action")
    serial = data.get("serial")

    if not action:
        return jsonify({"ok": False, "error": "Missing action"}), 400

    try:
        _ensure_device(serial)
        if action == "poweroff":
            _run(_adb_cmd(serial, "shell", "reboot -p || reboot poweroff"))
            return jsonify({"ok": True, "message": "Power off signal sent to device."})
        elif action == "reboot":
            _run(_adb_cmd(serial, "reboot"))
            return jsonify({"ok": True, "message": "Rebooting device..."})
        elif action == "recovery":
            _run(_adb_cmd(serial, "reboot", "recovery"))
            return jsonify({"ok": True, "message": "Rebooting device to Recovery mode..."})
        elif action == "bootloader":
            _run(_adb_cmd(serial, "reboot", "bootloader"))
            return jsonify({"ok": True, "message": "Rebooting device to Bootloader/Fastboot mode..."})
        else:
            return jsonify({"ok": False, "error": f"Invalid power action: {action}"}), 400
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/junk_scan")
def api_junk_scan():
    serial = request.args.get("serial")
    try:
        res = scan_junk_files(serial)
        return jsonify(res)
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/junk_clean", methods=["POST"])
def api_junk_clean():
    serial = request.args.get("serial") or (request.get_json(silent=True) or {}).get("serial")
    try:
        res = clean_junk_files(serial)
        return jsonify(res)
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/system_info")
def api_system_info():
    serial = request.args.get("serial")
    try:
        info = get_system_info(serial)
        return jsonify({"ok": True, "info": info})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/set_anim_scale", methods=["POST"])
def api_set_anim_scale():
    data = request.get_json(force=True, silent=True) or {}
    scale_raw = str(data.get("scale", "1.0")).strip().lower()
    serial = data.get("serial")

    # Whitelist/common values + numeric validation to prevent shell injection.
    allowed = {
        "0": "0",
        "0.0": "0",
        "0.5": "0.5",
        "1": "1.0",
        "1.0": "1.0",
        "1.5": "1.5",
        "2": "2.0",
        "2.0": "2.0",
    }

    if scale_raw in allowed:
        scale = allowed[scale_raw]
    else:
        try:
            val = float(scale_raw)
            if val < 0 or val > 10:
                raise ValueError
            scale = f"{val}"
        except ValueError:
            return jsonify({"ok": False, "error": "Invalid animation scale."}), 400

    try:
        _ensure_device(serial)
        _run(_adb_cmd(serial, "shell", f"settings put global window_animation_scale {scale}"))
        _run(_adb_cmd(serial, "shell", f"settings put global transition_animation_scale {scale}"))
        _run(_adb_cmd(serial, "shell", f"settings put global animator_duration_scale {scale}"))
        return jsonify({"ok": True, "message": f"Animation scale set to {scale}x"})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/screenshot")
def api_screenshot():
    serial = request.args.get("serial")
    try:
        _ensure_device(serial)
        tmpdir = tempfile.mkdtemp(prefix="cap_")
        local_png = os.path.join(tmpdir, "screen.png")
        
        # Take screencap to /sdcard/screen.png then pull
        _run(_adb_cmd(serial, "shell", "screencap -p /sdcard/screen_temp.png"), timeout=15)
        _run(_adb_cmd(serial, "pull", "/sdcard/screen_temp.png", local_png), timeout=15)
        _run(_adb_cmd(serial, "shell", "rm -f /sdcard/screen_temp.png"), timeout=10)

        if os.path.exists(local_png):
            with open(local_png, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("utf-8")
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"ok": True, "image": f"data:image/png;base64,{b64}"})
        else:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return jsonify({"ok": False, "error": "Failed to capture screenshot."}), 400
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/shell", methods=["POST"])
def api_shell():
    data = request.get_json(force=True, silent=True) or {}
    cmd_str = data.get("command")
    serial = data.get("serial")

    if not cmd_str:
        return jsonify({"ok": False, "error": "Empty command."}), 400

    try:
        _ensure_device(serial)
        cp = _run(_adb_cmd(serial, "shell", cmd_str), timeout=30)
        return jsonify({
            "ok": True,
            "stdout": cp.stdout,
            "stderr": cp.stderr,
            "returncode": cp.returncode
        })
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


# Wireless Pair Routes (preserved)

@app.route("/api/known_devices")
def api_known_devices():
    return jsonify(load_known_devices())

@app.route("/api/forget_device", methods=["POST"])
def api_forget_device():
    data = request.get_json(force=True, silent=True) or {}
    ip = data.get("ip")
    return jsonify(forget_device(ip))

def _add_device_worker(nickname):
    _set_add_status(phase="waiting_usb", message="Plug in your phone via USB with USB debugging enabled...", result=None)
    try:
        while True:
            with _lock:
                if STATE["add_device"]["cancel"]:
                    _set_add_status(phase="idle", message="Cancelled.")
                    return

            devices = devices_list()
            usb_devices = [d for d in devices if not d["is_wireless"]]
            ready = next((d for d in usb_devices if d["state"] == "device"), None)
            unauthorized = next((d for d in usb_devices if d["state"] == "unauthorized"), None)

            if ready:
                break
            elif unauthorized:
                _set_add_status(phase="authorizing", message="Check your phone and tap 'Allow USB debugging'...")
            else:
                _set_add_status(phase="waiting_usb", message="Waiting for a phone to be plugged in via USB...")

            time.sleep(2)

        _set_add_status(phase="setting_up", message="Device detected, starting wireless setup...")
        result = setup_wireless_for_usb_device(
            ready["serial"], nickname=nickname,
            on_status=lambda msg: _set_add_status(message=msg),
        )
        if result["ok"]:
            with _lock:
                STATE["active_serial"] = f'{result["ip"]}:5555'
                STATE["active_label"] = nickname or result["ip"]
            _set_add_status(phase="done", message="Connected wirelessly!", result=result)
        else:
            _set_add_status(phase="error", message=result["error"], result=result)
    finally:
        with _lock:
            STATE["add_device"]["running"] = False
            STATE["add_device"]["cancel"] = False

@app.route("/api/add_device/start", methods=["POST"])
def api_add_device_start():
    data = request.get_json(force=True, silent=True) or {}
    nickname = data.get("nickname")
    with _lock:
        if STATE["add_device"]["running"]:
            return jsonify({"ok": False, "error": "Setup already in progress."}), 400
        STATE["add_device"]["running"] = True
        STATE["add_device"]["cancel"] = False
    t = threading.Thread(target=_add_device_worker, args=(nickname,), daemon=True)
    t.start()
    return jsonify({"ok": True})

@app.route("/api/add_device/poll")
def api_add_device_poll():
    with _lock:
        return jsonify(STATE["add_device"])

@app.route("/api/add_device/cancel", methods=["POST"])
def api_add_device_cancel():
    with _lock:
        STATE["add_device"]["cancel"] = True
    return jsonify({"ok": True})


# Main Single-Page HTML Dashboard Template

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Android Power Manager & ADB Toolkit</title>
  <style>
    :root {
      --bg-primary: #0a0e17;
      --bg-secondary: #111827;
      --bg-tertiary: #1f293d;
      --bg-glass: rgba(31, 41, 61, 0.65);
      --bg-modal: rgba(17, 24, 39, 0.92);
      
      --accent-cyan: #06b6d4;
      --accent-cyan-glow: rgba(6, 182, 212, 0.3);
      --accent-green: #10b981;
      --accent-green-glow: rgba(16, 185, 129, 0.3);
      --accent-red: #ef4444;
      --accent-red-glow: rgba(239, 68, 68, 0.3);
      --accent-purple: #8b5cf6;
      --accent-amber: #f59e0b;
      
      --text-primary: #f9fafb;
      --text-secondary: #9ca3af;
      --text-muted: #6b7280;
      
      --border: rgba(255, 255, 255, 0.08);
      --border-light: rgba(255, 255, 255, 0.15);
      --shadow: rgba(0, 0, 0, 0.5);
      --font-mono: Consolas, 'Courier New', monospace;
    }

    * {
      box-sizing: border-box;
      margin: 0;
      padding: 0;
      font-family: 'Segoe UI', Arial, sans-serif;
    }

    body {
      background: var(--bg-primary);
      color: var(--text-primary);
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      overflow-x: hidden;
      background-image: 
        radial-gradient(circle at 10% 20%, rgba(6, 182, 212, 0.08) 0%, transparent 40%),
        radial-gradient(circle at 90% 80%, rgba(139, 92, 246, 0.08) 0%, transparent 40%);
    }

    /* Glass Container */
    .glass-card {
      background: var(--bg-glass);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      border: 1px solid var(--border);
      border-radius: 16px;
      box-shadow: 0 8px 32px var(--shadow);
    }

    /* Header Bar */
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 1.2rem 2rem;
      background: rgba(17, 24, 39, 0.8);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
      position: sticky;
      top: 0;
      z-index: 100;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 0.75rem;
      font-size: 1.25rem;
      font-weight: 700;
      color: var(--text-primary);
      letter-spacing: -0.5px;
    }
    .brand-icon {
      width: 32px;
      height: 32px;
      background: linear-gradient(135deg, var(--accent-cyan), var(--accent-purple));
      border-radius: 10px;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 0 15px var(--accent-cyan-glow);
    }

    .header-controls {
      display: flex;
      align-items: center;
      gap: 1rem;
    }

    .device-badge {
      display: flex;
      align-items: center;
      gap: 0.5rem;
      padding: 0.5rem 1rem;
      background: var(--bg-tertiary);
      border: 1px solid var(--border-light);
      border-radius: 20px;
      font-size: 0.875rem;
      font-weight: 500;
    }
    .status-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--accent-red);
      box-shadow: 0 0 8px var(--accent-red-glow);
    }
    .status-dot.online {
      background: var(--accent-green);
      box-shadow: 0 0 8px var(--accent-green-glow);
    }

    /* Buttons */
    .btn {
      display: inline-flex;
      align-items: center;
      gap: 0.5rem;
      padding: 0.6rem 1.2rem;
      border-radius: 10px;
      border: 1px solid transparent;
      font-size: 0.875rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1);
      outline: none;
    }
    .btn:active {
      transform: scale(0.97);
    }

    .btn-primary {
      background: linear-gradient(135deg, var(--accent-cyan), #0284c7);
      color: #fff;
      box-shadow: 0 4px 14px var(--accent-cyan-glow);
    }
    .btn-primary:hover {
      filter: brightness(1.1);
      box-shadow: 0 6px 20px var(--accent-cyan-glow);
    }

    .btn-success {
      background: linear-gradient(135deg, var(--accent-green), #059669);
      color: #fff;
      box-shadow: 0 4px 14px var(--accent-green-glow);
    }
    .btn-success:hover {
      filter: brightness(1.1);
    }

    .btn-danger {
      background: linear-gradient(135deg, var(--accent-red), #dc2626);
      color: #fff;
      box-shadow: 0 4px 14px var(--accent-red-glow);
    }
    .btn-danger:hover {
      filter: brightness(1.1);
    }

    .btn-secondary {
      background: var(--bg-tertiary);
      border-color: var(--border-light);
      color: var(--text-primary);
    }
    .btn-secondary:hover {
      background: rgba(255, 255, 255, 0.1);
    }

    /* Layout Main */
    main {
      flex: 1;
      max-width: 1400px;
      width: 100%;
      margin: 0 auto;
      padding: 2rem;
      display: flex;
      flex-direction: column;
      gap: 2rem;
    }

    /* Quick Dashboard Stats */
    .dashboard-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 1.25rem;
    }

    .stat-card {
      padding: 1.25rem;
      display: flex;
      align-items: center;
      gap: 1rem;
    }
    .stat-icon {
      width: 48px;
      height: 48px;
      border-radius: 12px;
      display: flex;
      align-items: center;
      justify-content: center;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid var(--border);
    }
    .stat-val {
      font-size: 1.5rem;
      font-weight: 700;
      line-height: 1.2;
    }
    .stat-lbl {
      font-size: 0.8rem;
      color: var(--text-secondary);
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }

    /* Main Navigation Tabs */
    .tabs-bar {
      display: flex;
      gap: 0.75rem;
      border-bottom: 1px solid var(--border);
      padding-bottom: 0.5rem;
      overflow-x: auto;
    }

    .tab-btn {
      padding: 0.75rem 1.25rem;
      border-radius: 10px;
      background: transparent;
      border: none;
      color: var(--text-secondary);
      font-weight: 600;
      font-size: 0.9rem;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 0.5rem;
      transition: all 0.2s ease;
      white-space: nowrap;
    }
    .tab-btn:hover {
      color: var(--text-primary);
      background: rgba(255, 255, 255, 0.05);
    }
    .tab-btn.active {
      color: var(--accent-cyan);
      background: rgba(6, 182, 212, 0.12);
      border: 1px solid rgba(6, 182, 212, 0.3);
    }

    /* Tab Content Section */
    .tab-content {
      display: none;
      flex-direction: column;
      gap: 1.5rem;
    }
    .tab-content.active {
      display: flex;
    }

    /* App Manager Toolbar */
    .app-toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 1rem;
      padding: 1.25rem;
    }

    .search-box {
      position: relative;
      flex: 1;
      min-width: 260px;
    }
    .search-input {
      width: 100%;
      padding: 0.7rem 1rem 0.7rem 2.5rem;
      background: var(--bg-tertiary);
      border: 1px solid var(--border-light);
      border-radius: 10px;
      color: var(--text-primary);
      font-size: 0.875rem;
      outline: none;
    }
    .search-input:focus {
      border-color: var(--accent-cyan);
      box-shadow: 0 0 0 3px var(--accent-cyan-glow);
    }
    .search-icon {
      position: absolute;
      left: 0.85rem;
      top: 50%;
      transform: translateY(-50%);
      color: var(--text-muted);
    }

    .filter-pills {
      display: flex;
      gap: 0.5rem;
    }
    .pill {
      padding: 0.4rem 0.85rem;
      border-radius: 20px;
      font-size: 0.8rem;
      font-weight: 600;
      background: var(--bg-tertiary);
      color: var(--text-secondary);
      border: 1px solid var(--border);
      cursor: pointer;
    }
    .pill.active {
      background: var(--accent-cyan);
      color: #fff;
      border-color: var(--accent-cyan);
    }

    /* Bulk Action Floating Bar */
    .bulk-bar {
      display: none;
      align-items: center;
      justify-content: space-between;
      padding: 0.85rem 1.5rem;
      background: linear-gradient(135deg, rgba(6, 182, 212, 0.2), rgba(139, 92, 246, 0.2));
      border: 1px solid var(--accent-cyan);
      border-radius: 12px;
      box-shadow: 0 4px 20px var(--shadow);
    }
    .bulk-bar.visible {
      display: flex;
    }

    /* App Grid / List */
    .app-list {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
      gap: 1rem;
    }

    .app-card {
      padding: 1rem;
      display: flex;
      align-items: center;
      gap: 1rem;
      position: relative;
      transition: transform 0.2s ease, border-color 0.2s ease;
    }
    .app-card:hover {
      transform: translateY(-2px);
      border-color: var(--border-light);
    }
    .app-card.selected {
      border-color: var(--accent-cyan);
      background: rgba(6, 182, 212, 0.08);
    }

    .app-checkbox {
      width: 18px;
      height: 18px;
      accent-color: var(--accent-cyan);
      cursor: pointer;
    }

    .app-icon-letter {
      width: 48px;
      height: 48px;
      border-radius: 12px;
      background: var(--bg-tertiary);
      border: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: 700;
      font-size: 1.2rem;
      color: var(--accent-cyan);
      flex-shrink: 0;
    }

    .app-details {
      flex: 1;
      min-width: 0;
    }
    .app-name {
      font-size: 0.95rem;
      font-weight: 600;
      color: var(--text-primary);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .app-pkg {
      font-size: 0.75rem;
      color: var(--text-muted);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      font-family: var(--font-mono);
    }
    .app-tags {
      display: flex;
      gap: 0.35rem;
      margin-top: 0.35rem;
    }
    .tag {
      font-size: 0.65rem;
      font-weight: 700;
      padding: 0.15rem 0.4rem;
      border-radius: 4px;
      text-transform: uppercase;
    }
    .tag-system { background: rgba(245, 158, 11, 0.2); color: var(--accent-amber); }
    .tag-user { background: rgba(16, 185, 129, 0.2); color: var(--accent-green); }
    .tag-disabled { background: rgba(239, 68, 68, 0.2); color: var(--accent-red); }

    .app-actions {
      display: flex;
      gap: 0.35rem;
    }
    .btn-icon {
      padding: 0.45rem;
      border-radius: 8px;
      background: var(--bg-tertiary);
      border: 1px solid var(--border);
      color: var(--text-secondary);
      cursor: pointer;
    }
    .btn-icon:hover {
      color: var(--text-primary);
      background: rgba(255, 255, 255, 0.1);
    }
    .btn-icon.btn-danger:hover {
      background: var(--accent-red);
      color: #fff;
    }

    /* Power Controls Grid */
    .power-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 1.5rem;
    }
    .power-card {
      padding: 2rem;
      display: flex;
      flex-direction: column;
      align-items: center;
      text-align: center;
      gap: 1rem;
    }
    .power-icon {
      width: 64px;
      height: 64px;
      border-radius: 20px;
      display: flex;
      align-items: center;
      justify-content: center;
    }

    /* APK Installer Dropzone */
    .dropzone {
      border: 2px dashed var(--border-light);
      border-radius: 16px;
      padding: 4rem 2rem;
      text-align: center;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 1rem;
      cursor: pointer;
      transition: all 0.3s ease;
    }
    .dropzone:hover, .dropzone.drag-over {
      border-color: var(--accent-cyan);
      background: rgba(6, 182, 212, 0.05);
    }

    /* Console / Terminal */
    .terminal-box {
      background: #000;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1rem;
      font-family: var(--font-mono);
      font-size: 0.85rem;
      color: #10b981;
      height: 350px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 0.5rem;
    }

    /* Toast Notification */
    .toast-container {
      position: fixed;
      bottom: 2rem;
      right: 2rem;
      z-index: 1000;
      display: flex;
      flex-direction: column;
      gap: 0.75rem;
    }
    .toast {
      padding: 1rem 1.5rem;
      border-radius: 12px;
      background: var(--bg-modal);
      border: 1px solid var(--border-light);
      color: var(--text-primary);
      box-shadow: 0 10px 30px var(--shadow);
      display: flex;
      align-items: center;
      gap: 0.75rem;
      font-size: 0.9rem;
      animation: slideIn 0.3s forwards;
    }
    .toast.success { border-color: var(--accent-green); }
    .toast.error { border-color: var(--accent-red); }

    @keyframes slideIn {
      from { transform: translateX(100%); opacity: 0; }
      to { transform: translateX(0); opacity: 1; }
    }

    /* Modal */
    .modal-overlay {
      position: fixed;
      top: 0; left: 0; right: 0; bottom: 0;
      background: rgba(0,0,0,0.75);
      backdrop-filter: blur(8px);
      z-index: 900;
      display: none;
      align-items: center;
      justify-content: center;
    }
    .modal-overlay.active { display: flex; }
    .modal-box {
      width: 100%;
      max-width: 480px;
      padding: 2rem;
    }
  </style>
</head>
<body>

  <!-- Top Header -->
  <header>
    <div class="brand">
      <div class="brand-icon">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
          <path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/>
        </svg>
      </div>
      <span>Android Power ADB Manager</span>
    </div>

    <div class="header-controls">
      <div class="device-badge">
        <div id="statusDot" class="status-dot"></div>
        <span id="deviceText">Searching device...</span>
      </div>

      <button id="switchDeviceBtn" class="btn btn-secondary" style="display: none;" onclick="openDeviceSelectModal()" title="Switch Connected Device">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M16 11c1.66 0 2.99-1.34 2.99-3S17.66 5 16 5c-1.66 0-3 1.34-3 3s1.34 3 3 3zm-8 0c1.66 0 2.99-1.34 2.99-3S9.66 5 8 5C6.34 5 5 6.34 5 8s1.34 3 3 3zm0 2c-2.33 0-7 1.17-7 3.5V19h14v-2.5c0-2.33-4.67-3.5-7-3.5zm8 0c-.29 0-.62.02-.97.05 1.16.84 1.97 1.97 1.97 3.45V19h6v-2.5c0-2.33-4.67-3.5-7-3.5z"/>
        </svg>
        <span>Switch Device</span>
      </button>

      <button class="btn btn-secondary" onclick="openPairModal()">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M5 12h14M12 5l7 7-7 7"/></svg>
        Pair Wireless ADB
      </button>

      <button class="btn btn-secondary" onclick="refreshState()" title="Refresh ADB State">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
      </button>
    </div>
  </header>

  <!-- Main Container -->
  <main>
    <!-- Hardware & Stats Dashboard -->
    <div class="dashboard-grid">
      <div class="glass-card stat-card">
        <div class="stat-icon" style="color: var(--accent-green);">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="7" width="16" height="10" rx="2"/><path d="M22 11v2"/></svg>
        </div>
        <div>
          <div id="statBattery" class="stat-val">--%</div>
          <div id="statBatterySub" class="stat-lbl">Battery Level</div>
        </div>
      </div>

      <div class="glass-card stat-card">
        <div class="stat-icon" style="color: var(--accent-cyan);">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 2v20M18 2v20M2 6h20M2 18h20"/></svg>
        </div>
        <div>
          <div id="statRAM" class="stat-val">-- / -- MB</div>
          <div class="stat-lbl">RAM Memory Usage</div>
        </div>
      </div>

      <div class="glass-card stat-card">
        <div class="stat-icon" style="color: var(--accent-purple);">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M9 9h6v6H9z"/></svg>
        </div>
        <div>
          <div id="statApps" class="stat-val">0</div>
          <div class="stat-lbl">Installed Applications</div>
        </div>
      </div>

      <div class="glass-card stat-card">
        <div class="stat-icon" style="color: var(--accent-amber);">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 12H2M5 12V8a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v4M4 12v6a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-6"/></svg>
        </div>
        <div style="width: 100%;">
          <div id="statStorage" class="stat-val">-- / -- GB</div>
          <div class="stat-lbl">Storage Used</div>
        </div>
      </div>

      <div class="glass-card stat-card">
        <div class="stat-icon" style="color: var(--accent-amber);">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg>
        </div>
        <div>
          <button class="btn btn-success" onclick="trimCacheOneClick()">
            ⚡ 1-Click Speed Boost
          </button>
        </div>
      </div>

      <div class="glass-card stat-card">
        <div class="stat-icon" style="color: var(--accent-red);">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M10 11v6M14 11v6"/></svg>
        </div>
        <div>
          <button class="btn btn-danger" onclick="triggerInstantDebloat()" style="background: linear-gradient(135deg, #ef4444, #b91c1c);">
            🚀 Instant Debloat
          </button>
        </div>
      </div>
    </div>

    <!-- Navigation Tabs -->
    <div class="tabs-bar">
      <button class="tab-btn active" data-tab="apps" onclick="switchTab('apps', event)">
        📱 App & Bloatware Manager
      </button>
      <button class="tab-btn" data-tab="power" onclick="switchTab('power', event)">
        ⚡ Power & Reboot
      </button>
      <button class="tab-btn" data-tab="install" onclick="switchTab('install', event)">
        📦 APK Installer
      </button>
      <button class="tab-btn" data-tab="cleaner" onclick="switchTab('cleaner', event)">
        🧹 Junk Cleaner & Trim
      </button>
      <button class="tab-btn" data-tab="tools" onclick="switchTab('tools', event)">
        🛠️ ADB Tools & Console
      </button>
    </div>

    <!-- Tab 1: App & Bloatware Manager -->
    <div id="tab-apps" class="tab-content active">
      <div class="glass-card app-toolbar">
        <div class="search-box">
          <svg class="search-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/></svg>
          <input type="text" id="appSearch" class="search-input" placeholder="Search apps by name or package (e.g. facebook, bloatware)..." oninput="filterApps()">
        </div>

        <div class="filter-pills">
          <button class="pill active" onclick="setAppCategory('all', this)">All Apps</button>
          <button class="pill" onclick="setAppCategory('user', this)">User Apps</button>
          <button class="pill" onclick="setAppCategory('system', this)">System Apps</button>
        </div>

        <button class="btn btn-danger" onclick="triggerInstantDebloat()" style="background: linear-gradient(135deg, #ef4444, #b91c1c); box-shadow: 0 4px 14px var(--accent-red-glow);">
          🚀 Instant Debloat
        </button>

        <button class="btn btn-secondary" onclick="loadApps()">
          Refresh Apps
        </button>
      </div>

      <!-- Bulk Action Bar -->
      <div id="bulkBar" class="bulk-bar">
        <span id="bulkCountText" style="font-weight: 600;">0 apps selected</span>
        <div style="display: flex; gap: 0.5rem;">
          <button class="btn btn-secondary" onclick="bulkAction('force_stop')">Force Stop</button>
          <button class="btn btn-secondary" onclick="bulkAction('clear_data')">Clear Data</button>
          <button class="btn btn-secondary" onclick="bulkAction('disable')">Disable</button>
          <button class="btn btn-danger" onclick="bulkAction('uninstall')">Uninstall Selected</button>
        </div>
      </div>

      <!-- Apps Grid -->
      <div id="appList" class="app-list">
        <!-- Rendered dynamically -->
      </div>
    </div>

    <!-- Tab 2: Power Controls -->
    <div id="tab-power" class="tab-content">
      <div class="power-grid">
        <div class="glass-card power-card">
          <div class="power-icon" style="background: rgba(239, 68, 68, 0.15); color: var(--accent-red);">
            <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18.36 6.64a9 9 0 1 1-12.73 0M12 2v10"/></svg>
          </div>
          <h3>Power Off Phone</h3>
          <p style="font-size: 0.85rem; color: var(--text-secondary);">Completely shut down the Android device via ADB signal.</p>
          <button class="btn btn-danger" onclick="confirmPower('poweroff', 'Shutdown Device?')">Shutdown Phone</button>
        </div>

        <div class="glass-card power-card">
          <div class="power-icon" style="background: rgba(6, 182, 212, 0.15); color: var(--accent-cyan);">
            <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
          </div>
          <h3>Restart System</h3>
          <p style="font-size: 0.85rem; color: var(--text-secondary);">Perform a standard soft reboot of the Android operating system.</p>
          <button class="btn btn-primary" onclick="confirmPower('reboot', 'Reboot Phone?')">Restart System</button>
        </div>

        <div class="glass-card power-card">
          <div class="power-icon" style="background: rgba(139, 92, 246, 0.15); color: var(--accent-purple);">
            <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
          </div>
          <h3>Reboot to Recovery</h3>
          <p style="font-size: 0.85rem; color: var(--text-secondary);">Reboot directly into Android Stock or TWRP Recovery environment.</p>
          <button class="btn btn-secondary" onclick="confirmPower('recovery', 'Reboot to Recovery?')">Reboot Recovery</button>
        </div>

        <div class="glass-card power-card">
          <div class="power-icon" style="background: rgba(245, 158, 11, 0.15); color: var(--accent-amber);">
            <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg>
          </div>
          <h3>Fastboot / Bootloader</h3>
          <p style="font-size: 0.85rem; color: var(--text-secondary);">Reboot into Bootloader mode for fastboot flashing.</p>
          <button class="btn btn-secondary" onclick="confirmPower('bootloader', 'Reboot to Bootloader?')">Reboot Bootloader</button>
        </div>
      </div>
    </div>

    <!-- Tab 3: APK Installer -->
    <div id="tab-install" class="tab-content">
      <div class="glass-card dropzone" id="apkDropzone" onclick="document.getElementById('apkFile').click()">
        <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="var(--accent-cyan)" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12"/></svg>
        <h3>Browse or Drag & Drop APK File</h3>
        <p style="color: var(--text-secondary); font-size: 0.9rem;">Select any Android application (.apk) from your laptop/PC to install directly onto your device.</p>
        <input type="file" id="apkFile" accept=".apk" style="display: none;" onchange="uploadAPK(this.files[0])">
      </div>
      <div id="installStatus" style="text-align: center; font-weight: 600;"></div>
    </div>

    <!-- Tab 4: Junk Cleaner -->
    <div id="tab-cleaner" class="tab-content">
      <div class="glass-card" style="padding: 2rem; display: flex; flex-direction: column; gap: 1.5rem;">
        <div style="display: flex; justify-content: space-between; align-items: center;">
          <div>
            <h2>Junk & Cache Storage Cleaner</h2>
            <p style="color: var(--text-secondary); font-size: 0.9rem;">Scans device storage for unnecessary thumbnail caches, log files, temporary residual files, and app caches.</p>
          </div>
          <button class="btn btn-primary" onclick="scanJunk()">Scan Junk Files</button>
        </div>

        <div id="junkReport" style="display: flex; gap: 2rem; background: var(--bg-tertiary); padding: 1.5rem; border-radius: 12px;">
          <div>
            <div id="junkMB" style="font-size: 2rem; font-weight: 700; color: var(--accent-amber);">0 MB</div>
            <div style="font-size: 0.8rem; color: var(--text-secondary);">ESTIMATED JUNK</div>
          </div>
          <div>
            <div id="junkCount" style="font-size: 2rem; font-weight: 700; color: var(--text-primary);">0</div>
            <div style="font-size: 0.8rem; color: var(--text-secondary);">FILES DISCOVERED</div>
          </div>
          <div style="margin-left: auto; display: flex; align-items: center;">
            <button class="btn btn-success" onclick="cleanJunk()">Clean All Junk</button>
          </div>
        </div>

        <div>
          <h3>Animation Speed Optimizer</h3>
          <p style="color: var(--text-secondary); font-size: 0.85rem; margin-bottom: 1rem;">Speed up your phone's UI by adjusting Android window animation scale.</p>
          <div style="display: flex; gap: 0.75rem;">
            <button class="btn btn-secondary" onclick="setAnimScale('0.5')">🚀 0.5x Ultra Fast</button>
            <button class="btn btn-secondary" onclick="setAnimScale('1.0')">⚖️ 1.0x Default</button>
            <button class="btn btn-secondary" onclick="setAnimScale('0')">⚡ 0.0x Instant (No Animations)</button>
          </div>
        </div>
      </div>
    </div>

    <!-- Tab 5: Tools & Terminal -->
    <div id="tab-tools" class="tab-content">
      <div class="glass-card" style="padding: 1.5rem; display: flex; flex-direction: column; gap: 1rem;">
        <div style="display: flex; justify-content: space-between; align-items: center;">
          <h3>Live Screen Mirror Snapshot</h3>
          <button class="btn btn-primary" onclick="takeScreenshot()">📷 Capture Screenshot</button>
        </div>
        <div id="screenContainer" style="text-align: center; min-height: 200px; display: flex; align-items: center; justify-content: center; background: #000; border-radius: 12px; overflow: hidden;">
          <span style="color: var(--text-muted);">Tap "Capture Screenshot" to grab the current phone screen.</span>
        </div>
      </div>

      <div class="glass-card" style="padding: 1.5rem; display: flex; flex-direction: column; gap: 1rem;">
        <h3>Interactive ADB Shell Console</h3>
        <div id="terminal" class="terminal-box">
          <div>Android ADB Shell Console Ready. Type command below...</div>
        </div>
        <div style="display: flex; gap: 0.75rem;">
          <input type="text" id="cmdInput" class="search-input" style="font-family: var(--font-mono);" placeholder="adb shell command (e.g. getprop ro.product.model)..." onkeydown="if(event.key==='Enter') execShell()">
          <button class="btn btn-primary" onclick="execShell()">Run</button>
        </div>
      </div>
    </div>
  </main>

  <!-- Modal Overlay -->
  <div id="modalOverlay" class="modal-overlay">
    <div class="glass-card modal-box">
      <h3 id="modalTitle" style="margin-bottom: 1rem;">Pair Wireless ADB</h3>
      <div id="modalBody" style="color: var(--text-secondary); margin-bottom: 1.5rem; line-height: 1.5;">
        Plug in your phone via USB once with USB debugging enabled. We will automatically configure TCP/IP 5555 and pair wirelessly!
      </div>
      <div style="display: flex; justify-content: flex-end; gap: 0.75rem;">
        <button class="btn btn-secondary" onclick="closeModal()">Cancel</button>
        <button id="modalConfirmBtn" class="btn btn-primary" onclick="startPairingWorker()">Start Pairing</button>
      </div>
    </div>
  </div>

  <!-- Toast Container -->
  <div id="toastContainer" class="toast-container"></div>

  <script>
    let activeSerial = null;
    let installedApps = [];
    let selectedPackages = new Set();
    let currentCategory = 'all';

    async function init() {
      await refreshState();
      loadApps();
      loadSystemInfo();
    }

    async function refreshState() {
      try {
        const res = await fetch('/api/state').then(r => r.json());
        const switchBtn = document.getElementById('switchDeviceBtn');

        if (res.no_device) {
          activeSerial = null;
          document.getElementById('statusDot').className = 'status-dot';
          document.getElementById('deviceText').textContent = 'No Device Connected';
          if (switchBtn) switchBtn.style.display = 'none';
          if (res.error) showToast(res.error, 'error');
          return;
        }

        if (res.needs_selection) {
          activeSerial = null;
          document.getElementById('statusDot').className = 'status-dot';
          document.getElementById('deviceText').textContent = 'Select a Device';
          if (switchBtn) switchBtn.style.display = 'inline-flex';
          showSelectDeviceModal(res.live_devices);
          return;
        }

        if (res.active_serial) {
          activeSerial = res.active_serial;
          document.getElementById('statusDot').className = 'status-dot online';
          document.getElementById('deviceText').textContent = res.active_label || activeSerial;
          
          if (switchBtn) {
            if (res.live_devices && res.live_devices.length > 1) {
              switchBtn.style.display = 'inline-flex';
            } else {
              switchBtn.style.display = 'none';
            }
          }
        }
      } catch(e) {
        showToast('Error connecting to backend API', 'error');
      }
    }

    async function openDeviceSelectModal() {
      try {
        const res = await fetch('/api/state').then(r => r.json());
        if (res.live_devices && res.live_devices.length > 0) {
          showSelectDeviceModal(res.live_devices);
        } else {
          showToast('No live devices connected.', 'warning');
        }
      } catch(e) {
        showToast('Failed to fetch connected devices list', 'error');
      }
    }

    function showSelectDeviceModal(devices) {
      document.getElementById('modalTitle').textContent = 'Select Connected Device';
      
      let listHtml = devices.map(d => {
        const isCurrent = d.serial === activeSerial;
        return `
          <div class="device-select-item" onclick="selectDevice('${d.serial}')" style="display:flex; align-items:center; gap:0.75rem; padding:0.85rem 1rem; margin-bottom:0.5rem; background:var(--bg-tertiary); border:1px solid ${isCurrent ? 'var(--accent-cyan)' : 'var(--border-light)'}; border-radius:12px; cursor:pointer; transition:all 0.2s ease;">
            <div style="color:${isCurrent ? 'var(--accent-cyan)' : 'var(--text-secondary)'}; flex-shrink:0;">
              <svg width="24" height="24" viewBox="0 0 24 24" fill="currentColor">
                <path d="M17 1.01L7 1c-1.1 0-2 .9-2 2v18c0 1.1.9 2 2 2h10c1.1 0 2-.9 2-2V3c0-1.1-.9-1.99-2-1.99zM17 19H7V5h10v14z"/>
              </svg>
            </div>
            <div style="flex:1;">
              <div style="font-weight:600; font-size:0.95rem; color:var(--text-primary);">${d.nickname}</div>
              <div style="font-size:0.8rem; color:var(--text-muted); font-family:var(--font-mono);">${d.serial} ${d.is_wireless ? '(Wireless)' : '(USB)'}</div>
            </div>
            ${isCurrent ? '<span style="font-size:0.75rem; background:rgba(6,182,212,0.2); color:var(--accent-cyan); padding:0.25rem 0.6rem; border-radius:6px; font-weight:600;">ACTIVE</span>' : ''}
          </div>
        `;
      }).join('');

      document.getElementById('modalBody').innerHTML = `
        <p style="margin-bottom: 1rem; color:var(--text-secondary); font-size:0.9rem;">Multiple connected devices detected. Tap a device to select it:</p>
        <div style="max-height: 300px; overflow-y: auto;">
          ${listHtml}
        </div>
      `;

      document.getElementById('modalConfirmBtn').style.display = 'none';
      document.getElementById('modalOverlay').classList.add('active');
    }

    async function selectDevice(serial) {
      try {
        const res = await fetch('/api/select_device', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ serial })
        }).then(r => r.json());

        if (res.ok) {
          closeModal();
          await refreshState();
          loadApps();
          loadSystemInfo();
          showToast('Device switched successfully!', 'success');
        } else {
          showToast(res.error || 'Failed to select device', 'error');
        }
      } catch(e) {
        showToast('Error switching device', 'error');
      }
    }

    async function loadSystemInfo() {
      if (!activeSerial) return;
      try {
        const res = await fetch(`/api/system_info?serial=${encodeURIComponent(activeSerial)}`).then(r => r.json());
        if (res.ok) {
          const info = res.info;
          document.getElementById('statBattery').textContent = info.battery_level;
          document.getElementById('statBatterySub').textContent = `${info.battery_status} • ${info.battery_temp}`;
          document.getElementById('statRAM').textContent = `${info.ram_used_mb} / ${info.ram_total_mb} MB`;
          document.getElementById('statStorage').textContent = `${info.storage_used_gb} / ${info.storage_total_gb} GB`;
        }
      } catch(e) {}
    }

    async function loadApps() {
      if (!activeSerial) return;
      document.getElementById('appList').innerHTML = '<div style="grid-column: 1/-1; text-align:center; padding:3rem; color:var(--text-muted);">Loading installed packages via ADB...</div>';
      try {
        const res = await fetch(`/api/apps?serial=${encodeURIComponent(activeSerial)}`).then(r => r.json());
        if (res.ok) {
          installedApps = res.apps;
          document.getElementById('statApps').textContent = res.total;
          filterApps();
        } else {
          showToast(res.error, 'error');
        }
      } catch(e) {
        showToast('Failed to fetch apps list', 'error');
      }
    }

    function letterAvatarColor(seed) {
      const palette = ['#06b6d4', '#8b5cf6', '#10b981', '#f59e0b', '#ef4444', '#3b82f6', '#ec4899', '#14b8a6'];
      let hash = 0;
      for (let i = 0; i < seed.length; i++) hash = (hash * 31 + seed.charCodeAt(i)) >>> 0;
      return palette[hash % palette.length];
    }

    function filterApps() {
      const q = document.getElementById('appSearch').value.toLowerCase();
      const container = document.getElementById('appList');
      container.innerHTML = '';

      const filtered = installedApps.filter(app => {
        const matchesCat = (currentCategory === 'all') || (app.category === currentCategory);
        const matchesSearch = app.label.toLowerCase().includes(q) || app.package.toLowerCase().includes(q);
        return matchesCat && matchesSearch;
      });

      if (filtered.length === 0) {
        container.innerHTML = '<div style="grid-column: 1/-1; text-align:center; padding:3rem; color:var(--text-muted);">No matching applications found.</div>';
        return;
      }

      filtered.forEach(app => {
        const card = document.createElement('div');
        card.className = `glass-card app-card ${selectedPackages.has(app.package) ? 'selected' : ''}`;
        
        const isChecked = selectedPackages.has(app.package);
        const initial = app.label.charAt(0).toUpperCase();
        const avatarColor = letterAvatarColor(app.package);

        card.innerHTML = `
          <input type="checkbox" class="app-checkbox" ${isChecked ? 'checked' : ''} onchange="toggleSelectApp('${app.package}', this.checked)">
          <div class="app-icon-letter" style="color: ${avatarColor}; border-color: ${avatarColor}44;">${initial}</div>
          <div class="app-details">
            <div class="app-name" title="${app.label}">${app.label}</div>
            <div class="app-pkg" title="${app.package}">${app.package}</div>
            <div class="app-tags">
              <span class="tag ${app.is_system ? 'tag-system' : 'tag-user'}">${app.category}</span>
              ${app.is_disabled ? '<span class="tag tag-disabled">disabled</span>' : ''}
            </div>
          </div>
          <div class="app-actions">
            <button class="btn-icon" title="Force Stop" onclick="appAction('force_stop', '${app.package}')">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
            </button>
            <button class="btn-icon" title="Clear Data & Cache" onclick="appAction('clear_data', '${app.package}')">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2m3 0-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>
            </button>
            <button class="btn-icon" title="${app.is_disabled ? 'Enable App' : 'Disable App'}" onclick="appAction('${app.is_disabled ? 'enable' : 'disable'}', '${app.package}')">
              ${app.is_disabled
                ? '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 12l2 2 4-4M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z"/></svg>'
                : '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M4.9 4.9l14.2 14.2"/></svg>'}
            </button>
            <button class="btn-icon btn-danger" title="Uninstall Application" onclick="uninstallApp('${app.package}')">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
            </button>
          </div>
        `;
        container.appendChild(card);
      });
    }

    function setAppCategory(cat, btn) {
      currentCategory = cat;
      document.querySelectorAll('.filter-pills .pill').forEach(p => p.classList.remove('active'));
      btn.classList.add('active');
      filterApps();
    }

    function toggleSelectApp(pkg, checked) {
      if (checked) selectedPackages.add(pkg);
      else selectedPackages.delete(pkg);
      
      const bulkBar = document.getElementById('bulkBar');
      if (selectedPackages.size > 0) {
        bulkBar.classList.add('visible');
        document.getElementById('bulkCountText').textContent = `${selectedPackages.size} apps selected`;
      } else {
        bulkBar.classList.remove('visible');
      }
      filterApps();
    }

    const ACTION_LABELS = {
      force_stop: 'Force-stopping',
      clear_data: 'Clearing data & cache for',
      disable: 'Disabling',
      enable: 'Enabling'
    };

    async function appAction(action, pkg) {
      showToast(`${ACTION_LABELS[action] || 'Processing'} ${pkg}...`, 'info');
      try {
        const res = await fetch('/api/app_action', {
          method: 'POST',
          headers: {'Content-Type':'application/json'},
          body: JSON.stringify({action, package: pkg, serial: activeSerial})
        }).then(r => r.json());

        if (res.ok) {
          showToast(res.message, 'success');
          loadApps();
        } else {
          showToast(res.error, 'error');
        }
      } catch(e) {
        showToast(`Failed to run ${action} on ${pkg}`, 'error');
      }
    }

    async function uninstallApp(pkg) {
      if (!confirm(`Are you sure you want to uninstall ${pkg}?`)) return;
      showToast(`Uninstalling ${pkg}...`, 'info');
      const res = await fetch('/api/app_action', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({action: 'uninstall', package: pkg, serial: activeSerial})
      }).then(r => r.json());

      if (res.ok) {
        showToast(res.message, 'success');
        loadApps();
      } else {
        showToast(res.error, 'error');
      }
    }

    async function bulkAction(action) {
      const pkgs = Array.from(selectedPackages);
      if (pkgs.length === 0) return;
      if (!confirm(`Perform ${action} on ${pkgs.length} selected apps?`)) return;

      showToast(`Processing ${pkgs.length} apps...`, 'info');
      const res = await fetch('/api/apps_bulk_action', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({action, packages: pkgs, serial: activeSerial})
      }).then(r => r.json());

      if (res.ok) {
        showToast(`Processed ${res.processed} of ${res.total} apps.`, 'success');
        selectedPackages.clear();
        document.getElementById('bulkBar').classList.remove('visible');
        loadApps();
      } else {
        showToast(res.error, 'error');
      }
    }

    async function triggerInstantDebloat(packagesToRetry = null) {
      if (!activeSerial) {
        showToast('No device active/selected.', 'error');
        return;
      }

      const isRetry = Array.isArray(packagesToRetry) && packagesToRetry.length > 0;
      const countLabel = isRetry ? `${packagesToRetry.length} failed package(s)` : 'the curated bloatware list';

      if (!isRetry) {
        if (!confirm('Run Instant Debloat?\\n\\nThis will uninstall/disable packages from the curated bloatware list (Meta/Facebook, Oppo/Realme/ColorOS, Xiaomi/MIUI, Samsung/OneUI, Google/Partner bloatware) and verify removal.')) {
          return;
        }
      }

      document.getElementById('modalTitle').textContent = isRetry ? 'Retrying Instant Debloat...' : 'Running Instant Debloat...';
      document.getElementById('modalBody').innerHTML = `
        <div style="text-align: center; padding: 1.5rem 0;">
          <div style="font-size: 2.5rem; margin-bottom: 1rem;">🧹</div>
          <div style="font-weight: 600; font-size: 1.1rem; color: var(--text-primary); margin-bottom: 0.5rem;">
            ${isRetry ? 'Retrying failed packages...' : 'Uninstalling bloatware packages autonomously...'}
          </div>
          <div style="font-size: 0.875rem; color: var(--text-secondary);">
            Running ADB uninstall & disable-user across ${countLabel}. Verifying removal upon completion.
          </div>
        </div>
      `;
      document.getElementById('modalConfirmBtn').style.display = 'none';
      document.getElementById('modalOverlay').classList.add('active');

      try {
        const res = await fetch('/api/instant_debloat', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            serial: activeSerial,
            packages: packagesToRetry
          })
        }).then(r => r.json());

        if (res.ok) {
          showDebloatResultModal(res);
          loadApps();
          loadSystemInfo();
        } else {
          closeModal();
          showToast(res.error || 'Instant debloat failed.', 'error');
        }
      } catch (e) {
        closeModal();
        showToast('Error executing Instant Debloat API.', 'error');
      }
    }

    function showDebloatResultModal(res) {
      document.getElementById('modalTitle').textContent = res.all_clean ? '✅ Instant Debloat Complete!' : '⚠️ Instant Debloat Verification';
      
      let html = `<div style="display:flex; flex-direction:column; gap:1rem;">`;
      html += `<div style="font-weight:600; color:${res.all_clean ? 'var(--accent-green)' : 'var(--accent-amber)'}; font-size:1rem;">${res.message}</div>`;

      if (res.successful && res.successful.length > 0) {
        html += `
          <div>
            <div style="font-size:0.8rem; font-weight:700; color:var(--accent-green); margin-bottom:0.35rem;">
              SUCCESSFULLY UNINSTALLED/DISABLED (${res.successful.length}):
            </div>
            <div style="max-height:120px; overflow-y:auto; background:var(--bg-tertiary); padding:0.5rem 0.75rem; border-radius:8px; font-family:var(--font-mono); font-size:0.75rem; color:var(--text-primary);">
              ${res.successful.map(p => `<div>✓ ${p}</div>`).join('')}
            </div>
          </div>
        `;
      }

      if (res.retried && res.retried.length > 0) {
        html += `
          <div style="font-size:0.8rem; color:var(--accent-cyan);">
            🔄 Retried ${res.retried.length} package(s) automatically during verification pass.
          </div>
        `;
      }

      if (res.failed && res.failed.length > 0) {
        html += `
          <div>
            <div style="font-size:0.8rem; font-weight:700; color:var(--accent-red); margin-bottom:0.35rem;">
              NOT UNINSTALLED AFTER RETRY (${res.failed.length}):
            </div>
            <div style="max-height:120px; overflow-y:auto; background:rgba(239,68,68,0.1); border:1px solid rgba(239,68,68,0.3); padding:0.5rem 0.75rem; border-radius:8px; font-family:var(--font-mono); font-size:0.75rem; color:var(--accent-red);">
              ${res.failed.map(p => `<div>✗ ${p}</div>`).join('')}
            </div>
          </div>
        `;
      }

      if (res.already_clean && res.already_clean.length > 0 && !res.successful.length && !res.failed.length) {
        html += `
          <div style="font-size:0.85rem; color:var(--text-secondary);">
            All ${res.already_clean.length} target packages were already absent or disabled on your device.
          </div>
        `;
      }

      html += `<div style="font-size:0.8rem; color:var(--text-muted); border-top:1px solid var(--border); padding-top:0.5rem;">
        💡 Tip: Rebooting your phone is recommended after debloating to finalize changes.
      </div>`;
      html += `</div>`;

      document.getElementById('modalBody').innerHTML = html;

      const confirmBtn = document.getElementById('modalConfirmBtn');
      confirmBtn.style.display = 'inline-flex';
      confirmBtn.disabled = false;

      if (res.failed && res.failed.length > 0) {
        window._failedDebloatPkgs = res.failed;
        confirmBtn.className = 'btn btn-danger';
        confirmBtn.textContent = '🔁 Retry Failed Packages';
        confirmBtn.onclick = () => triggerInstantDebloat(window._failedDebloatPkgs);
      } else {
        confirmBtn.className = 'btn btn-primary';
        confirmBtn.textContent = '🔄 Reboot Phone Now';
        confirmBtn.onclick = () => { closeModal(); confirmPower('reboot', 'Reboot Phone?'); };
      }

      document.getElementById('modalOverlay').classList.add('active');
    }

    async function trimCacheOneClick() {
      showToast('Clearing system & app cache...', 'info');
      const res = await fetch('/api/trim_cache', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({serial: activeSerial})
      }).then(r => r.json());

      if (res.ok) {
        showToast(res.message, 'success');
        loadSystemInfo();
      } else {
        showToast(res.error, 'error');
      }
    }

    async function scanJunk() {
      showToast('Scanning storage for junk files...', 'info');
      const res = await fetch(`/api/junk_scan?serial=${encodeURIComponent(activeSerial)}`).then(r => r.json());
      if (res.ok) {
        document.getElementById('junkMB').textContent = `${res.total_mb} MB`;
        document.getElementById('junkCount').textContent = res.count;
        showToast(`Scan complete! Found ${res.count} junk items.`, 'success');
      }
    }

    async function cleanJunk() {
      showToast('Cleaning junk files...', 'info');
      const res = await fetch('/api/junk_clean', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({serial: activeSerial})
      }).then(r => r.json());

      if (res.ok) {
        showToast(res.message, 'success');
        document.getElementById('junkMB').textContent = '0 MB';
        document.getElementById('junkCount').textContent = '0';
      }
    }

    async function uploadAPK(file) {
      if (!file) return;
      const formData = new FormData();
      formData.append('apk', file);
      formData.append('serial', activeSerial);

      document.getElementById('installStatus').textContent = `Installing ${file.name}... Please wait.`;
      showToast(`Uploading and installing ${file.name}...`, 'info');

      try {
        const res = await fetch('/api/install_apk', {
          method: 'POST',
          body: formData
        }).then(r => r.json());

        if (res.ok) {
          showToast(res.message, 'success');
          document.getElementById('installStatus').textContent = res.message;
          loadApps();
        } else {
          showToast(res.error, 'error');
          document.getElementById('installStatus').textContent = res.error;
        }
      } catch(e) {
        showToast('APK Installation failed', 'error');
      }
    }

    async function confirmPower(action, title) {
      if (!confirm(`Confirm Action: ${title}`)) return;
      showToast(`Sending signal: ${action}...`, 'warning');
      const res = await fetch('/api/power_action', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({action, serial: activeSerial})
      }).then(r => r.json());

      if (res.ok) {
        showToast(res.message, 'success');
      } else {
        showToast(res.error, 'error');
      }
    }

    async function setAnimScale(scale) {
      const res = await fetch('/api/set_anim_scale', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({scale, serial: activeSerial})
      }).then(r => r.json());

      if (res.ok) showToast(res.message, 'success');
      else showToast(res.error, 'error');
    }

    async function takeScreenshot() {
      showToast('Capturing screenshot...', 'info');
      const res = await fetch(`/api/screenshot?serial=${encodeURIComponent(activeSerial)}`).then(r => r.json());
      if (res.ok) {
        const container = document.getElementById('screenContainer');
        container.innerHTML = `<img src="${res.image}" style="max-height: 450px; border-radius: 12px; box-shadow: 0 8px 30px var(--shadow);">`;
        showToast('Screenshot captured!', 'success');
      } else {
        showToast(res.error, 'error');
      }
    }

    async function execShell() {
      const input = document.getElementById('cmdInput');
      const cmd = input.value.trim();
      if (!cmd) return;

      const term = document.getElementById('terminal');
      term.innerHTML += `<div style="color:var(--accent-cyan);">$ adb shell ${cmd}</div>`;
      input.value = '';

      const res = await fetch('/api/shell', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({command: cmd, serial: activeSerial})
      }).then(r => r.json());

      if (res.ok) {
        term.innerHTML += `<div>${res.stdout || res.stderr || '(empty response)'}</div>`;
      } else {
        term.innerHTML += `<div style="color:var(--accent-red);">${res.error}</div>`;
      }
      term.scrollTop = term.scrollHeight;
    }

    function switchTab(name, evt) {
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));

      const btn = (evt && evt.currentTarget) || document.querySelector(`.tab-btn[data-tab="${name}"]`);
      if (btn) btn.classList.add('active');
      document.getElementById(`tab-${name}`).classList.add('active');
    }

    function openPairModal() {
      document.getElementById('modalTitle').textContent = 'Pair Wireless ADB';
      document.getElementById('modalBody').innerHTML = `
        Plug in your phone via USB once with USB debugging enabled. We will automatically configure TCP/IP 5555 and pair wirelessly!
        <div style="margin-top:1rem;">
          <input type="text" id="addDeviceNickname" class="search-input" placeholder="Nickname (Optional, e.g. My Phone)">
        </div>
      `;
      document.getElementById('modalConfirmBtn').style.display = 'inline-flex';
      document.getElementById('modalConfirmBtn').disabled = false;
      document.getElementById('modalConfirmBtn').textContent = 'Start Pairing';
      document.getElementById('modalConfirmBtn').onclick = startPairingWorker;
      document.getElementById('modalOverlay').classList.add('active');
    }
    function closeModal() {
      document.getElementById('modalOverlay').classList.remove('active');
    }

    async function startPairingWorker() {
      const nickInput = document.getElementById('addDeviceNickname');
      const nickname = nickInput ? nickInput.value.trim() : 'Wireless Phone';
      document.getElementById('modalConfirmBtn').disabled = true;
      const res = await fetch('/api/add_device/start', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({nickname: nickname || 'Wireless Phone'})
      }).then(r => r.json());

      if (res.ok) {
        pollPairing();
      } else {
        showToast(res.error, 'error');
        document.getElementById('modalConfirmBtn').disabled = false;
      }
    }

    async function pollPairing() {
      const res = await fetch('/api/add_device/poll').then(r => r.json());
      document.getElementById('modalBody').textContent = res.message;

      if (res.phase === 'done') {
        showToast('Wireless Pairing Complete!', 'success');
        closeModal();
        refreshState();
      } else if (res.phase === 'error') {
        showToast(res.message, 'error');
        document.getElementById('modalConfirmBtn').disabled = false;
      } else {
        setTimeout(pollPairing, 2000);
      }
    }

    function showToast(msg, type = 'info') {
      const container = document.getElementById('toastContainer');
      const toast = document.createElement('div');
      toast.className = `toast ${type}`;
      toast.textContent = msg;
      container.appendChild(toast);
      setTimeout(() => toast.remove(), 4000);
    }

    // Drag and drop APK
    const dropzone = document.getElementById('apkDropzone');
    dropzone.addEventListener('dragover', (e) => { e.preventDefault(); dropzone.classList.add('drag-over'); });
    dropzone.addEventListener('dragleave', () => dropzone.classList.remove('drag-over'));
    dropzone.addEventListener('drop', (e) => {
      e.preventDefault();
      dropzone.classList.remove('drag-over');
      if (e.dataTransfer.files.length > 0) uploadAPK(e.dataTransfer.files[0]);
    });

    init();
  </script>
</body>
</html>
"""

if __name__ == "__main__":
    threading.Thread(target=try_reconnect_known_devices, kwargs={"timeout_each": 2}, daemon=True).start()
    
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    
    print("=" * 70)
    print("  Android Power Manager & ADB Toolkit")
    print("=" * 70)
    print(f"  Server: http://{host}:{port}")
    print("  Features:")
    print("  • Bloatware & Package Manager (Uninstall, Disable, Bulk Select)")
    print("  • Cache Clearer & One-Go Speed Booster")
    print("  • APK Installer (Browse & Drag-and-Drop)")
    print("  • Power Controls (Power off, Reboot, Recovery, Bootloader)")
    print("  • Storage Junk File Cleaner")
    print("  • Live Screenshot & Shell Terminal")
    print("=" * 70)
    
    webbrowser.open(f'http://{host}:{port}/')
    app.run(host=host, port=port, debug=False)
