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
   * Download from the [Official Android Developer Portal](https://android.com), or ensure `adb` is added to your system `PATH` (or placed in the script's directory).
3. **Android Device Setup:**
   * Go to **Settings** → **About phone** → tap **Build number** 7 times to unlock **Developer options**.
   * Open **Developer options** and enable **USB debugging** (and **Wireless debugging** if connecting over Wi-Fi).

---

## 🚀 Quick Start & Installation

Because this toolkit uses **only Python's built-in standard library**, you do not need to install any third-party Python packages.

### 1. Clone the Repository
```bash
git clone https://github.com
cd android-adb-power-tools
```

### 2. Run the Toolkit
```bash
python main.py
```
*(Replace `main.py` with your entry script filename if different.)*

---

## 📡 Connecting Your Device Wirelessly (Android 11+)

1. Connect your phone and PC to the **same Wi-Fi network**.
2. On your Android device, go to **Settings** → **Developer options** → **Wireless debugging** and turn it **On**.
3. Tap **Pair device with pairing code** to view your IP address, pairing port, and 6-digit code.
4. Use the toolkit's Wireless Connect menu (or pair via terminal):

```bash
adb pair <IP_ADDRESS>:<PAIRING_PORT>
adb connect <IP_ADDRESS>:<PORT>
```

Once connected, you can unplug your USB cable and manage your device completely wirelessly.

---

## 🛡️ Safety Disclaimer

Removing core system packages via ADB can cause boot loops or break system features if critical Android components are uninstalled. Always double-check package names before removing system apps—a factory reset will restore uninstalled system packages if anything goes wrong.

---

## 🤝 Contributing

This project is open source and community-driven. Issues, feature requests, and pull requests are welcome!
