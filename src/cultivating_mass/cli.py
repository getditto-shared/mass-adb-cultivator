#!/usr/bin/env python3
"""
Cultivating Mass - Batch phone provisioning for ATAK + Ditto

Installs all APKs from apk-to-install/ folder (ATAK first), then pushes
the Ditto license and default prefs.
"""

import argparse
import subprocess
import sys
import os
import time
import signal
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from . import __version__ as VERSION

# Working directory (where user runs the command)
WORK_DIR = Path.cwd()

# Try to import rich for nice terminal UI
try:
    from rich.console import Console
    from rich.table import Table
    from rich.live import Live
    from rich.panel import Panel
    from rich.layout import Layout
    from rich.text import Text
    from rich import box
    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

# Try to import yaml for config
try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False

# Configuration paths (relative to working directory)
APK_DIR = WORK_DIR / "apk-to-install"
LICENSES_DIR = WORK_DIR / "licenses"
PREFS_DIR = WORK_DIR / "prefs"
CONFIG_FILE = WORK_DIR / "config.yaml"

# Config (loaded from YAML or defaults)
app_permissions_config: dict = {}
uninstall_packages: list[str] = []

# Default packages to uninstall
DEFAULT_UNINSTALL_PACKAGES = [
    "com.atakmap",
    "com.dittofederal",
    "io.ditto",
]

# Default app to launch on completion (confirms provisioning worked)
DEFAULT_LAUNCH_ON_COMPLETE = "com.atakmap.app.civ"


def load_config() -> tuple[dict, list[str], str | None, int, str | None]:
    """Load configuration from YAML file. Returns (app_permissions, uninstall_packages, dump_pouch_dir, max_parallel, launch_on_complete)."""
    if not YAML_AVAILABLE:
        return {}, DEFAULT_UNINSTALL_PACKAGES.copy(), None, 16, DEFAULT_LAUNCH_ON_COMPLETE
    if not CONFIG_FILE.exists():
        return {}, DEFAULT_UNINSTALL_PACKAGES.copy(), None, 16, DEFAULT_LAUNCH_ON_COMPLETE
    try:
        with open(CONFIG_FILE) as f:
            config = yaml.safe_load(f) or {}

        uninstall_pkgs = config.pop("uninstall_packages", None)
        if uninstall_pkgs is None:
            uninstall_pkgs = DEFAULT_UNINSTALL_PACKAGES.copy()

        dump_pouch_dir = config.pop("dump_pouch", None)
        max_parallel = config.pop("max_parallel_devices", 16)

        # Launch on complete: package name, or false/null to disable
        launch_on_complete = config.pop("launch_on_complete", DEFAULT_LAUNCH_ON_COMPLETE)
        if launch_on_complete is False or launch_on_complete == "false":
            launch_on_complete = None

        return config, uninstall_pkgs, dump_pouch_dir, max_parallel, launch_on_complete
    except Exception as e:
        print(f"Warning: Failed to load config.yaml: {e}")
        return {}, DEFAULT_UNINSTALL_PACKAGES.copy(), None, 16, DEFAULT_LAUNCH_ON_COMPLETE


# State tracking
provisioned_devices: dict[str, dict] = {}
pending_devices: set[str] = set()
active_devices: set[str] = set()
disconnected_failures: set[str] = set()
log_messages: list[str] = []
MAX_LOG_MESSAGES = 15

# Control flags
shutdown_requested = False
uninstall_atak = False
dry_run_mode = False
skip_emulators = False
target_serial = None
wait_for_device_serial = None
force_stop_before = False
clear_atak_data = False
keep_data_on_uninstall = False
app_info_only = False
bugreport_folder = None
quiet_mode = False
debug_mode = False
dump_pouch_enabled = True
DUMP_POUCH_DIR = WORK_DIR / "dump-pouch"
max_parallel_devices = 16
launch_on_complete = DEFAULT_LAUNCH_ON_COMPLETE

# Cached device data
cached_adb_devices: list[str] = []
cached_usb_count: int = 0

# Persistent log file
LOG_FILE = WORK_DIR / "provisioning_log.txt"


def add_log(msg: str):
    """Add a message to the log buffer."""
    timestamp = datetime.now().strftime("%H:%M:%S")
    log_messages.append(f"[{timestamp}] {msg}")
    if len(log_messages) > MAX_LOG_MESSAGES:
        log_messages.pop(0)


def debug_log(msg: str):
    """Add a debug message (only if debug mode is enabled)."""
    if debug_mode:
        add_log(f"[DEBUG] {msg}")


def log_provisioned_device(serial: str, status: str):
    """Log a provisioned device to the persistent log file."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    success_count = len([d for d in provisioned_devices.values() if d['status'] == 'success'])
    failed_count = len([d for d in provisioned_devices.values() if d['status'] == 'failed'])
    total_count = success_count + failed_count

    log_line = f"{timestamp} | {serial} | {status.upper()} | Total: {total_count} (Success: {success_count}, Failed: {failed_count})\n"

    try:
        with open(LOG_FILE, "a") as f:
            f.write(log_line)
    except Exception as e:
        add_log(f"Error writing to log file: {e}")


def run_adb(serial: str, *args) -> subprocess.CompletedProcess:
    """Run an adb command for a specific device."""
    cmd = ["adb", "-s", serial] + list(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def get_connected_devices() -> list[str]:
    """Get list of connected device serial numbers."""
    try:
        result = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=5)
        devices = []
        for line in result.stdout.strip().split("\n")[1:]:
            if line.strip() and "\t" in line:
                parts = line.split("\t")
                if len(parts) >= 2 and parts[1].strip() == "device":
                    serial = parts[0].strip()
                    devices.append(serial)
        return devices
    except subprocess.TimeoutExpired:
        add_log("Warning: ADB devices command timed out")
        return []
    except Exception as e:
        add_log(f"Warning: ADB error: {e}")
        return []


def get_usb_android_devices() -> int:
    """Detect Android devices connected via USB."""
    try:
        if sys.platform == "darwin":
            result = subprocess.run(
                ["system_profiler", "SPUSBDataType"],
                capture_output=True, text=True, timeout=5
            )
            output = result.stdout.lower()
            count = 0
            indicators = ["samsung", "google", "pixel", "android", "adb", "lg electronics", "motorola", "oneplus", "xiaomi"]
            for indicator in indicators:
                count += output.count(indicator)
            return min(count, 30)
        else:
            result = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=5)
            output = result.stdout.lower()
            count = 0
            indicators = ["samsung", "google", "android", "lg electronics", "motorola", "oneplus", "xiaomi"]
            for indicator in indicators:
                count += output.count(indicator)
            return count
    except subprocess.TimeoutExpired:
        return -1
    except Exception:
        return -1


def refresh_device_cache():
    """Refresh the cached device lists."""
    global cached_adb_devices, cached_usb_count
    try:
        cached_adb_devices = get_connected_devices()
        cached_usb_count = get_usb_android_devices()
    except Exception as e:
        add_log(f"Error refreshing device cache: {e}")


def get_apks_to_install() -> list[Path]:
    """Get list of APKs to install, with ATAK first."""
    if not APK_DIR.exists():
        return []

    apks = list(APK_DIR.glob("*.apk"))

    atak_apks = [a for a in apks if a.name.upper().startswith("ATAK-")]
    other_apks = [a for a in apks if not a.name.upper().startswith("ATAK-")]

    atak_main = [a for a in atak_apks if "plugin" not in a.name.lower()]
    atak_plugins = [a for a in atak_apks if "plugin" in a.name.lower()]

    return atak_main + other_apks + atak_plugins


def get_license_file() -> Path | None:
    """Get the Ditto license file (.pdl)."""
    if not LICENSES_DIR.exists():
        return None
    pdl_files = list(LICENSES_DIR.glob("*.pdl"))
    return pdl_files[0] if pdl_files else None


def get_prefs_file() -> Path | None:
    """Get the default prefs file (.xml)."""
    if not PREFS_DIR.exists():
        return None
    xml_files = list(PREFS_DIR.glob("*.xml"))
    return xml_files[0] if xml_files else None


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=f"Cultivating Mass v{VERSION} - Batch provisioning for ATAK + Ditto",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Directory structure:
  apk-to-install/   All APKs go here (ATAK, Ditto plugin, etc.)
  licenses/         Ditto license file (.pdl)
  prefs/            Default ATAK preferences (.xml)

Examples:
  %(prog)s                      Install all APKs, license, and prefs
  %(prog)s --uninstall          Uninstall ATAK first, then install
  %(prog)s --dry-run            Preview what would be done
  %(prog)s --serial ABC123      Target specific device only
  %(prog)s --app-info           Show installed versions and exit
"""
    )

    parser.add_argument("--version", "-v", action="version", version=f"%(prog)s {VERSION}")

    parser.add_argument("--uninstall", action="store_true",
                        help="Uninstall ATAK before installing (clean install)")

    parser.add_argument("--dry-run", action="store_true",
                        help="Preview operations without executing")
    parser.add_argument("--serial", "-s", type=str, metavar="SERIAL",
                        help="Target specific device serial only")
    parser.add_argument("--skip-emulators", action="store_true",
                        help="Skip emulator devices")
    parser.add_argument("--wait-for-device", nargs="?", const="any", metavar="SERIAL",
                        help="Block until device connects (optionally specify serial)")

    parser.add_argument("--force-stop", action="store_true",
                        help="Force stop ATAK before operations")
    parser.add_argument("--clear-data", action="store_true",
                        help="Clear /sdcard/atak before provisioning")
    parser.add_argument("--keep-data", action="store_true",
                        help="Keep app data on uninstall (-k flag)")
    parser.add_argument("--no-dump-pouch", action="store_true",
                        help="Skip backing up APKs before uninstalling")
    parser.add_argument("--app-info", action="store_true",
                        help="Show ATAK/Ditto versions on all devices and exit")

    parser.add_argument("--bugreport", type=str, metavar="FOLDER",
                        help="Generate bug report to folder and exit")
    parser.add_argument("--quiet", "-q", action="store_true",
                        help="Minimal output")
    parser.add_argument("--debug", action="store_true",
                        help="Verbose debug output")

    return parser.parse_args()


def is_emulator(serial: str) -> bool:
    """Check if device is an emulator."""
    return serial.startswith("emulator-") or ":" in serial


def get_app_info(serial: str, package: str) -> dict:
    """Get app version and install info."""
    info = {"installed": False, "version": None, "install_time": None}
    try:
        result = run_adb(serial, "shell", "dumpsys", "package", package)
        if result.returncode == 0 and "Unable to find package" not in result.stdout:
            info["installed"] = True
            for line in result.stdout.split("\n"):
                line = line.strip()
                if line.startswith("versionName="):
                    info["version"] = line.split("=", 1)[1]
                elif line.startswith("firstInstallTime="):
                    info["install_time"] = line.split("=", 1)[1]
    except Exception:
        pass
    return info


def wait_for_device(serial: str = None, timeout: int = 300) -> str | None:
    """Block until device connects. Returns serial or None on timeout."""
    print(f"Waiting for device{' ' + serial if serial and serial != 'any' else ''}...")
    start = time.time()
    while time.time() - start < timeout:
        devices = get_connected_devices()
        if serial and serial != "any":
            if serial in devices:
                print(f"Device {serial} connected.")
                return serial
        elif devices:
            connected = devices[0]
            print(f"Device {connected} connected.")
            return connected
        time.sleep(1)
    print(f"Timeout waiting for device after {timeout}s")
    return None


def force_stop_atak(serial: str):
    """Force stop ATAK."""
    run_adb(serial, "shell", "am", "force-stop", "com.atakmap.app.civ")


def generate_bugreport(serial: str, output_dir: Path):
    """Generate bug report with logcat, screenshot, and dumpsys."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    device_dir = output_dir / f"{serial}_{timestamp}"
    device_dir.mkdir(exist_ok=True)

    print(f"[{serial}] Generating bugreport to {device_dir}...")

    try:
        run_adb(serial, "shell", "screencap", "-p", "/sdcard/screenshot.png")
        subprocess.run(
            ["adb", "-s", serial, "pull", "/sdcard/screenshot.png", str(device_dir / "screenshot.png")],
            capture_output=True, timeout=30
        )
        run_adb(serial, "shell", "rm", "/sdcard/screenshot.png")
        print(f"[{serial}] Screenshot captured")
    except Exception as e:
        print(f"[{serial}] Screenshot failed: {e}")

    try:
        result = subprocess.run(
            ["adb", "-s", serial, "logcat", "-d"],
            capture_output=True, text=True, timeout=60
        )
        (device_dir / "logcat.txt").write_text(result.stdout)
        print(f"[{serial}] Logcat captured")
    except Exception as e:
        print(f"[{serial}] Logcat failed: {e}")

    services = ["package", "battery", "meminfo", "activity"]
    for service in services:
        try:
            result = run_adb(serial, "shell", "dumpsys", service)
            (device_dir / f"dumpsys_{service}.txt").write_text(result.stdout)
        except Exception:
            pass
    print(f"[{serial}] Dumpsys captured")

    try:
        result = run_adb(serial, "shell", "dumpsys", "package", "com.atakmap.app.civ")
        (device_dir / "atak_package_info.txt").write_text(result.stdout)
    except Exception:
        pass

    try:
        props = ["ro.product.model", "ro.product.manufacturer", "ro.build.version.release", "ro.serialno"]
        device_info = []
        for prop in props:
            result = run_adb(serial, "shell", "getprop", prop)
            device_info.append(f"{prop}={result.stdout.strip()}")
        (device_dir / "device_info.txt").write_text("\n".join(device_info))
    except Exception:
        pass

    print(f"[{serial}] Bugreport complete: {device_dir}")


def grant_app_permissions(serial: str, package: str):
    """Grant permissions for an app based on config.yaml config."""
    config = app_permissions_config.get(package)
    if not config:
        return False

    permissions = config.get("permissions", [])
    for permission in permissions:
        run_adb(serial, "shell", "pm", "grant", package, permission)

    appops = config.get("appops", {})
    for op, value in appops.items():
        run_adb(serial, "shell", "appops", "set", "--uid", package, op, value)

    if config.get("battery_whitelist"):
        run_adb(serial, "shell", "dumpsys", "deviceidle", "whitelist", f"+{package}")

    return True


def get_third_party_packages(serial: str) -> list[str]:
    """Get list of third-party (non-system) packages."""
    try:
        result = run_adb(serial, "shell", "pm", "list", "packages", "-3")
        if result.returncode != 0:
            return []
        packages = []
        for line in result.stdout.strip().split("\n"):
            if line.startswith("package:"):
                packages.append(line[8:])
        return sorted(packages)
    except Exception:
        return []


def get_packages_to_uninstall(serial: str) -> list[str]:
    """Get list of installed packages matching uninstall prefixes."""
    packages = get_third_party_packages(serial)
    to_uninstall = []
    for pkg in packages:
        for prefix in uninstall_packages:
            if pkg.startswith(prefix):
                to_uninstall.append(pkg)
                break
    return to_uninstall


def get_apk_path(serial: str, package: str) -> str | None:
    """Get the APK path on device for a package."""
    try:
        result = run_adb(serial, "shell", "pm", "path", package)
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                if line.startswith("package:"):
                    return line[8:]
    except Exception:
        pass
    return None


def backup_apk(serial: str, package: str) -> bool:
    """Backup an APK from device to dump-pouch directory."""
    if not dump_pouch_enabled:
        return True

    DUMP_POUCH_DIR.mkdir(exist_ok=True)

    info = get_app_info(serial, package)
    version = info.get("version") or "unknown"
    filename = f"{package}-{version}.apk"
    dest_path = DUMP_POUCH_DIR / filename

    if dest_path.exists():
        add_log(f"[{serial}] APK already backed up: {filename}")
        return True

    apk_path = get_apk_path(serial, package)
    if not apk_path:
        add_log(f"[{serial}] Could not find APK path for {package}")
        return False

    try:
        result = subprocess.run(
            ["adb", "-s", serial, "pull", apk_path, str(dest_path)],
            capture_output=True, text=True, timeout=120
        )
        if result.returncode == 0:
            add_log(f"[{serial}] Backed up: {filename}")
            return True
        else:
            add_log(f"[{serial}] Failed to backup {package}: {result.stderr.strip()}")
            return False
    except Exception as e:
        add_log(f"[{serial}] Error backing up {package}: {e}")
        return False


def provision_device(serial: str) -> bool:
    """Run all provisioning steps on a single device."""
    try:
        if dry_run_mode:
            add_log(f"[{serial}] DRY RUN - would provision device")
            apks = get_apks_to_install()
            for apk in apks:
                add_log(f"[{serial}] DRY RUN - would install {apk.name}")
            license_file = get_license_file()
            if license_file:
                add_log(f"[{serial}] DRY RUN - would push license {license_file.name}")
            prefs_file = get_prefs_file()
            if prefs_file:
                add_log(f"[{serial}] DRY RUN - would push prefs {prefs_file.name}")
            for package in app_permissions_config:
                add_log(f"[{serial}] DRY RUN - would grant permissions for {package}")
            return True

        add_log(f"[{serial}] Starting provisioning...")

        if force_stop_before:
            force_stop_atak(serial)
            add_log(f"[{serial}] Force stopped ATAK")

        if clear_atak_data:
            run_adb(serial, "shell", "rm", "-rf", "/sdcard/atak")
            add_log(f"[{serial}] Cleared /sdcard/atak")

        if uninstall_atak:
            pkgs_to_remove = get_packages_to_uninstall(serial)
            if pkgs_to_remove:
                if dump_pouch_enabled:
                    add_log(f"[{serial}] Backing up {len(pkgs_to_remove)} APK(s) to dump-pouch...")
                    for pkg in pkgs_to_remove:
                        backup_apk(serial, pkg)

                add_log(f"[{serial}] Uninstalling {len(pkgs_to_remove)} package(s)...")
                for pkg in pkgs_to_remove:
                    run_adb(serial, "shell", "am", "force-stop", pkg)
                    if keep_data_on_uninstall:
                        run_adb(serial, "shell", "pm", "uninstall", "-k", "--user", "0", pkg)
                    else:
                        run_adb(serial, "shell", "pm", "uninstall", "--user", "0", pkg)
                        run_adb(serial, "shell", "pm", "uninstall", pkg)
                    add_log(f"[{serial}] Uninstalled {pkg}")
            else:
                add_log(f"[{serial}] No matching packages to uninstall")

        run_adb(serial, "shell", "svc", "bluetooth", "enable")
        add_log(f"[{serial}] Enabled Bluetooth")

        apks = get_apks_to_install()
        if not apks:
            add_log(f"[{serial}] No APKs found in {APK_DIR}")
            return False

        for apk in apks:
            add_log(f"[{serial}] Installing {apk.name}...")
            result = subprocess.run(
                ["adb", "-s", serial, "install", "-r", str(apk)],
                capture_output=True, text=True, timeout=300
            )
            if result.returncode != 0 and "Success" not in result.stdout:
                add_log(f"[{serial}] Install failed: {apk.name} - {result.stderr.strip()}")
                return False
            add_log(f"[{serial}] Installed {apk.name}")

        license_file = get_license_file()
        if license_file:
            run_adb(serial, "shell", "mkdir", "-p", "/sdcard/atak/tools/ditto")
            result = subprocess.run(
                ["adb", "-s", serial, "push", str(license_file), "/sdcard/atak/tools/ditto/identity.pdl"],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode != 0:
                add_log(f"[{serial}] License push failed: {result.stderr.strip()}")
            else:
                add_log(f"[{serial}] License pushed: {license_file.name}")
        else:
            add_log(f"[{serial}] No license file found")

        prefs_file = get_prefs_file()
        if prefs_file:
            run_adb(serial, "shell", "rm", "-rf", "/sdcard/atak/config/prefs/defaults")
            run_adb(serial, "shell", "mkdir", "-p", "/sdcard/atak/config/prefs")
            result = subprocess.run(
                ["adb", "-s", serial, "push", str(prefs_file), "/sdcard/atak/config/prefs/defaults"],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode != 0:
                add_log(f"[{serial}] Prefs push failed: {result.stderr.strip()}")
            else:
                add_log(f"[{serial}] Prefs pushed: {prefs_file.name}")
        else:
            add_log(f"[{serial}] No prefs file found")

        for package in app_permissions_config:
            if grant_app_permissions(serial, package):
                add_log(f"[{serial}] Granted permissions for {package}")

        # Launch app to confirm provisioning complete
        if launch_on_complete:
            run_adb(serial, "shell", "am", "start", "-n", f"{launch_on_complete}/.app.ATAKActivity")
            # Fallback to generic launch if specific activity fails
            run_adb(serial, "shell", "monkey", "-p", launch_on_complete, "-c", "android.intent.category.LAUNCHER", "1")
            add_log(f"[{serial}] Launched {launch_on_complete}")

        add_log(f"[{serial}] Provisioning complete!")

        return True
    except Exception as e:
        add_log(f"[{serial}] Error: {e}")
        return False


def provision_worker(serial: str):
    """Worker function to provision a device."""
    active_devices.add(serial)
    pending_devices.discard(serial)

    success = provision_device(serial)

    active_devices.discard(serial)
    status = "success" if success else "failed"
    provisioned_devices[serial] = {
        "status": status,
        "timestamp": datetime.now().strftime("%H:%M:%S"),
    }
    log_provisioned_device(serial, status)


def create_dashboard() -> "Layout":
    """Create the rich dashboard layout."""
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="main", ratio=1),
        Layout(name="log", size=MAX_LOG_MESSAGES + 2),
    )
    layout["main"].split_row(
        Layout(name="devices", ratio=2),
        Layout(name="stats", ratio=1),
    )
    return layout


def generate_header() -> "Panel":
    """Generate the header panel."""
    title = "Cultivating Mass - ATAK + Ditto Batch Provisioning"
    modes = []
    if dry_run_mode:
        modes.append("DRY RUN")
    if uninstall_atak:
        modes.append("UNINSTALL")
    if target_serial:
        modes.append(f"SERIAL: {target_serial}")
    if modes:
        title += f" [{', '.join(modes)}]"

    if dry_run_mode:
        style = "cyan"
    elif uninstall_atak:
        style = "yellow"
    else:
        style = "green"

    return Panel(
        Text(title, justify="center", style="bold white"),
        style=style,
        box=box.DOUBLE,
    )


def generate_device_table() -> "Table":
    """Generate the device status table."""
    table = Table(title="Devices", box=box.ROUNDED, expand=True)
    table.add_column("Serial", style="cyan", no_wrap=True)
    table.add_column("Status", justify="center")
    table.add_column("Time", justify="center")

    for serial in sorted(active_devices):
        table.add_row(serial, "[yellow]⟳ Provisioning[/yellow]", "-")

    for serial in sorted(pending_devices):
        table.add_row(serial, "[blue]◌ Pending[/blue]", "-")

    for serial, info in sorted(provisioned_devices.items()):
        if info["status"] == "success":
            status = "[green]✓ Complete[/green]"
        else:
            status = "[red]✗ Failed[/red]"
        table.add_row(serial, status, info["timestamp"])

    current = set(cached_adb_devices)
    new_devices = current - set(provisioned_devices.keys()) - active_devices - pending_devices
    for serial in sorted(new_devices):
        table.add_row(serial, "[dim]● Connected[/dim]", "-")

    if table.row_count == 0:
        table.add_row("[dim]No devices[/dim]", "-", "-")

    return table


def generate_stats() -> "Panel":
    """Generate the stats panel."""
    apks = get_apks_to_install()
    license_file = get_license_file()
    prefs_file = get_prefs_file()

    stats_text = Text()
    stats_text.append("Statistics\n\n", style="bold underline")
    stats_text.append(f"Connected (ADB):  {len(cached_adb_devices)}\n")
    stats_text.append(f"Connected (USB):  {cached_usb_count if cached_usb_count >= 0 else '?'}\n")
    stats_text.append(f"Provisioned:      {len([d for d in provisioned_devices.values() if d['status'] == 'success'])}\n")
    stats_text.append(f"Failed:           {len([d for d in provisioned_devices.values() if d['status'] == 'failed'])}\n")
    stats_text.append(f"In Progress:      {len(active_devices)}\n")
    stats_text.append(f"Pending:          {len(pending_devices)}\n")
    stats_text.append("\n")
    stats_text.append("APKs to Install\n\n", style="bold underline")
    for apk in apks:
        stats_text.append(f"  {apk.name}\n", style="dim")
    stats_text.append("\n")
    stats_text.append("Config Files\n\n", style="bold underline")
    stats_text.append(f"License: {license_file.name if license_file else 'NOT FOUND'}\n", style="dim")
    stats_text.append(f"Prefs:   {prefs_file.name if prefs_file else 'NOT FOUND'}\n", style="dim")

    stats_text.append("\n")
    stats_text.append("Active Flags\n\n", style="bold underline")
    if dry_run_mode:
        stats_text.append("--dry-run\n", style="cyan")
    if uninstall_atak:
        stats_text.append("--uninstall\n", style="yellow")
    if target_serial:
        stats_text.append(f"--serial {target_serial}\n", style="dim")
    if skip_emulators:
        stats_text.append("--skip-emulators\n", style="dim")
    if force_stop_before:
        stats_text.append("--force-stop\n", style="dim")
    if clear_atak_data:
        stats_text.append("--clear-data\n", style="yellow")
    if keep_data_on_uninstall:
        stats_text.append("--keep-data\n", style="dim")
    if not any([dry_run_mode, uninstall_atak, target_serial, skip_emulators,
                force_stop_before, clear_atak_data, keep_data_on_uninstall]):
        stats_text.append("[none]\n", style="dim")

    stats_text.append("\n")
    stats_text.append("[dim]Press Ctrl+C to exit[/dim]")

    return Panel(stats_text, title="Info", box=box.ROUNDED)


def generate_log_panel() -> "Panel":
    """Generate the log panel."""
    log_text = "\n".join(log_messages) if log_messages else "[dim]No activity yet[/dim]"
    return Panel(log_text, title="Activity Log", box=box.ROUNDED)


def update_dashboard(layout: "Layout"):
    """Update all dashboard components."""
    layout["header"].update(generate_header())
    layout["devices"].update(generate_device_table())
    layout["stats"].update(generate_stats())
    layout["log"].update(generate_log_panel())


def run_rich_gui():
    """Run the GUI with rich library."""
    global shutdown_requested

    console = Console()
    layout = create_dashboard()

    apks = get_apks_to_install()
    if not apks:
        console.print(f"[red]No APKs found in {APK_DIR}[/red]")
        sys.exit(1)

    license_file = get_license_file()
    prefs_file = get_prefs_file()

    mode_msg = "uninstall mode" if uninstall_atak else "install mode"
    add_log(f"Monitor started ({mode_msg}) - watching for devices...")
    add_log(f"Found {len(apks)} APK(s) to install")
    if license_file:
        add_log(f"License: {license_file.name}")
    if prefs_file:
        add_log(f"Prefs: {prefs_file.name}")

    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"SESSION START: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"{'='*80}\n")
    except Exception:
        pass

    refresh_device_cache()
    add_log(f"Found {len(cached_adb_devices)} device(s) connected")

    def signal_handler(signum, frame):
        global shutdown_requested
        shutdown_requested = True
        add_log("Shutting down...")

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    executor = ThreadPoolExecutor(max_workers=max_parallel_devices)

    with Live(layout, console=console, refresh_per_second=4, screen=True) as live:
        cycle_count = 0
        while not shutdown_requested:
            cycle_count += 1

            if cycle_count % 4 == 1:
                refresh_device_cache()

                current = set(cached_adb_devices)

                failed_devices = {s for s, info in provisioned_devices.items() if info['status'] == 'failed'}
                for serial in failed_devices:
                    if serial not in current:
                        disconnected_failures.add(serial)

                successful_devices = {s for s, info in provisioned_devices.items() if info['status'] == 'success'}
                new_devices = current - successful_devices - active_devices - pending_devices

                if target_serial:
                    new_devices = {s for s in new_devices if s == target_serial}
                if skip_emulators:
                    new_devices = {s for s in new_devices if not is_emulator(s)}

                for serial in list(new_devices):
                    if serial in failed_devices and serial not in disconnected_failures:
                        new_devices.discard(serial)

                for serial in new_devices:
                    is_retry = serial in disconnected_failures
                    if is_retry:
                        disconnected_failures.discard(serial)
                        del provisioned_devices[serial]
                        add_log(f"Retrying failed device: {serial}")
                    else:
                        add_log(f"New device detected: {serial}")
                    pending_devices.add(serial)
                    executor.submit(provision_worker, serial)

            update_dashboard(layout)
            time.sleep(0.25)

    executor.shutdown(wait=True)
    console.print("\n[green]Provisioning session complete![/green]")
    console.print(f"Total provisioned: {len([d for d in provisioned_devices.values() if d['status'] == 'success'])}")


def run_basic_gui():
    """Run a basic text-based GUI without rich."""
    global shutdown_requested

    if not quiet_mode:
        print("=" * 60)
        title = "  Cultivating Mass - ATAK + Ditto Batch Provisioning"
        modes = []
        if dry_run_mode:
            modes.append("DRY RUN")
        if uninstall_atak:
            modes.append("UNINSTALL")
        if target_serial:
            modes.append(f"SERIAL: {target_serial}")
        if modes:
            title += f" [{', '.join(modes)}]"
        print(title)
        print("=" * 60)
        print("")

    apks = get_apks_to_install()
    if not apks:
        print(f"ERROR: No APKs found in {APK_DIR}")
        sys.exit(1)

    license_file = get_license_file()
    prefs_file = get_prefs_file()

    if not quiet_mode:
        print(f"APKs to install: {len(apks)}")
        for apk in apks:
            print(f"  - {apk.name}")
        print(f"License: {license_file.name if license_file else 'NOT FOUND'}")
        print(f"Prefs: {prefs_file.name if prefs_file else 'NOT FOUND'}")
        print("")

    def signal_handler(signum, frame):
        global shutdown_requested
        shutdown_requested = True
        if not quiet_mode:
            print("\nShutting down...")

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    if not quiet_mode:
        print("Monitoring for devices... (Ctrl+C to exit)")
        print("")

    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"SESSION START: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"{'='*80}\n")
    except Exception:
        pass

    refresh_device_cache()
    if not quiet_mode:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Initial scan: {len(cached_adb_devices)} device(s) connected")

    executor = ThreadPoolExecutor(max_workers=max_parallel_devices)

    while not shutdown_requested:
        refresh_device_cache()

        current = set(cached_adb_devices)

        failed_devices = {s for s, info in provisioned_devices.items() if info['status'] == 'failed'}
        for serial in failed_devices:
            if serial not in current:
                disconnected_failures.add(serial)

        successful_devices = {s for s, info in provisioned_devices.items() if info['status'] == 'success'}
        new_devices = current - successful_devices - active_devices - pending_devices

        if target_serial:
            new_devices = {s for s in new_devices if s == target_serial}
        if skip_emulators:
            new_devices = {s for s in new_devices if not is_emulator(s)}

        for serial in list(new_devices):
            if serial in failed_devices and serial not in disconnected_failures:
                new_devices.discard(serial)

        for serial in new_devices:
            is_retry = serial in disconnected_failures
            if is_retry:
                disconnected_failures.discard(serial)
                del provisioned_devices[serial]
                if not quiet_mode:
                    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] Retrying failed device: {serial}")
            else:
                if not quiet_mode:
                    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] New device: {serial}")
            pending_devices.add(serial)
            executor.submit(provision_worker, serial)

        if not quiet_mode:
            success = len([d for d in provisioned_devices.values() if d['status'] == 'success'])
            failed = len([d for d in provisioned_devices.values() if d['status'] == 'failed'])
            print(f"\r[{datetime.now().strftime('%H:%M:%S')}] Connected: {len(cached_adb_devices)} | Done: {success} | Failed: {failed} | Active: {len(active_devices)}   ", end="", flush=True)

        time.sleep(1)

    executor.shutdown(wait=True)
    if not quiet_mode:
        print("\n")
        print("=" * 60)
        print(f"Session complete! Provisioned: {len([d for d in provisioned_devices.values() if d['status'] == 'success'])}")
        print("=" * 60)


def run_app_info():
    """Show app info for all connected devices and exit."""
    devices = get_connected_devices()
    if not devices:
        print("No devices connected")
        sys.exit(1)

    print("=" * 70)
    print("  Installed App Info")
    print("=" * 70)

    for serial in devices:
        if skip_emulators and is_emulator(serial):
            continue
        if target_serial and serial != target_serial:
            continue

        print(f"\nDevice: {serial}")

        packages = get_third_party_packages(serial)

        atak_packages = [p for p in packages if p.startswith("com.atakmap")]
        if atak_packages:
            print("  ATAK:")
            for pkg in atak_packages:
                info = get_app_info(serial, pkg)
                version = info.get("version") or "unknown"
                print(f"    {pkg} ({version})")
        else:
            print("  ATAK: not installed")

        ditto_packages = [p for p in packages if "ditto" in p.lower()]
        if ditto_packages:
            print("  Ditto:")
            for pkg in ditto_packages:
                info = get_app_info(serial, pkg)
                version = info.get("version") or "unknown"
                print(f"    {pkg} ({version})")
        else:
            print("  Ditto: not installed")

        other_packages = [p for p in packages if not p.startswith("com.atakmap") and "ditto" not in p.lower()]
        if other_packages:
            print("  Other third-party apps:")
            for pkg in other_packages:
                info = get_app_info(serial, pkg)
                version = info.get("version") or "unknown"
                print(f"    {pkg} ({version})")

    print("")
    sys.exit(0)


def run_bugreport(output_folder: str):
    """Generate bug reports for all connected devices and exit."""
    devices = get_connected_devices()
    if not devices:
        print("No devices connected")
        sys.exit(1)

    output_path = Path(output_folder)
    output_path.mkdir(parents=True, exist_ok=True)

    for serial in devices:
        if skip_emulators and is_emulator(serial):
            continue
        if target_serial and serial != target_serial:
            continue
        generate_bugreport(serial, output_path)

    print(f"\nBug reports saved to: {output_path}")
    sys.exit(0)


def main():
    global uninstall_atak, dry_run_mode, skip_emulators, target_serial
    global wait_for_device_serial, force_stop_before, clear_atak_data
    global keep_data_on_uninstall, app_info_only, bugreport_folder
    global quiet_mode, debug_mode, app_permissions_config, uninstall_packages
    global dump_pouch_enabled, DUMP_POUCH_DIR, max_parallel_devices, launch_on_complete

    args = parse_args()

    # Load configuration
    app_permissions_config, uninstall_packages, dump_pouch_path, max_parallel_devices, launch_on_complete = load_config()
    if dump_pouch_path:
        DUMP_POUCH_DIR = Path(dump_pouch_path)
        if not DUMP_POUCH_DIR.is_absolute():
            DUMP_POUCH_DIR = WORK_DIR / dump_pouch_path
    if not app_permissions_config and YAML_AVAILABLE:
        print("Warning: No config.yaml found or empty config")

    # Set global flags from args
    uninstall_atak = args.uninstall
    dry_run_mode = args.dry_run
    skip_emulators = args.skip_emulators
    target_serial = args.serial
    wait_for_device_serial = args.wait_for_device
    force_stop_before = args.force_stop
    clear_atak_data = args.clear_data
    keep_data_on_uninstall = args.keep_data
    dump_pouch_enabled = not args.no_dump_pouch
    app_info_only = args.app_info
    bugreport_folder = args.bugreport
    quiet_mode = args.quiet
    debug_mode = args.debug

    if wait_for_device_serial:
        serial = wait_for_device_serial if wait_for_device_serial != "any" else None
        result = wait_for_device(serial)
        if not result:
            sys.exit(1)
        if serial:
            target_serial = serial

    if app_info_only:
        run_app_info()

    if bugreport_folder:
        run_bugreport(bugreport_folder)

    if not quiet_mode:
        modes = []
        if uninstall_atak:
            modes.append("uninstall")
        if dry_run_mode:
            modes.append("dry-run")
        if skip_emulators:
            modes.append("skip-emulators")
        if target_serial:
            modes.append(f"serial={target_serial}")
        if force_stop_before:
            modes.append("force-stop")
        if clear_atak_data:
            modes.append("clear-data")
        if keep_data_on_uninstall:
            modes.append("keep-data")
        if modes:
            print(f"Mode: {', '.join(modes)}")

    if RICH_AVAILABLE:
        run_rich_gui()
    else:
        run_basic_gui()


if __name__ == "__main__":
    main()
