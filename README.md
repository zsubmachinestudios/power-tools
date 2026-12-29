<img width="1366" height="768" alt="power" src="https://github.com/user-attachments/assets/9a435942-ea46-48d4-b0a3-1e7615aa3a14" />

# Android ADB Power Tools 📱⚡

Take complete control of your Android device directly from your computer—**no internet, no cloud services, no bloatware apps, and zero external Python dependencies required.**

An offline-first, open-source ADB toolkit designed to make Android device management, debloating, and wireless control simple, fast, and accessible.

---

## ✨ Features

* **📡 Wireless ADB Connectivity:** Pair, connect, and manage your Android device over your local Wi-Fi network without needing a USB cable.
* **🧹 Bloatware Removal:** Identify, disable, or uninstall unwanted pre-installed system and carrier apps safely.
* **⚡ Power Management:** Remotely shutdown, reboot, or boot directly into Recovery / Bootloader modes.
* **💻 Direct Command Execution:** Run custom ADB shell commands and interact directly with your device from a clean interface.
* **📊 Memory & System Information:** Instantly inspect real-time RAM usage, storage capacity, battery health, and hardware specs.
* **🔒 100% Offline-First & Zero-Dependency:** Built purely with Python's standard library. No `pip install` packages, no telemetry, and no internet connection required after setup.

---

## 📋 Prerequisites

1. **Python 3.8+** installed on your computer (Windows, Linux, or macOS).
2. **Android SDK Platform Tools (`adb`):**
   * Download from the [[Official Android Developer Portal](https://android.com)](https://dl.google.com/android/repository/platform-tools-latest-windows.zip), or ensure `adb` is added to your system `PATH` (or placed in the script's directory).
3. **Android Device Setup:**
   * Go to **Settings** → **About phone** → tap **Build number** 7 times to unlock **Developer options**.
   * Open **Developer options** and enable **USB debugging** (and **Wireless debugging** if connecting over Wi-Fi).

---

## 🚀 Quick Start & Installation

Because this toolkit uses **only Python's built-in standard library**, you do not need to install any third-party Python packages.
you have to simply download script from release 

### Run the Power tools
```bash
python power.py
```
---


## 🛡️ Safety Disclaimer

Removing core system packages via ADB can cause boot loops or break system features if critical Android components are uninstalled. Always double-check package names before removing system apps—a factory reset will restore uninstalled system packages if anything goes wrong.

---

## 🤝 Contributing

This project is open source and community-driven. Issues, feature requests, and pull requests are welcome!
