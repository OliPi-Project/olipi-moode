
#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 OliPi Project

import os
import re
import subprocess
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from olipi_core.core_config import get_config, save_config

MOODE_DB = "/var/local/www/db/moode-sqlite3.db"

POLL_INTERVAL = 2
SWITCH_UNIT = "olipi-hdmi-switch"

def toggle_hdmi_mode(service_name):
    if get_config("screen", "current_screen", fallback="", type=str).upper() != "HDMI":
        return
    current_mode = get_config("screen", "hdmi_mode", fallback="standalone", type=str).lower()
    new_mode = ("terminal" if current_mode == "standalone" else "standalone")
    print(
        f"[HDMI Manager] Switching HDMI mode: "
        f"{current_mode} -> {new_mode}",
        flush=True,
    )
    save_config("hdmi_mode", new_mode, section="screen",)
    subprocess.run(["sudo", "systemctl", "restart", "--no-block", service_name],check=False,)

def _get_moode_settings():
    """Read the display-related settings used by the HDMI manager."""

    try:
        with sqlite3.connect(
            f"file:{MOODE_DB}?mode=ro",
            uri=True,
            timeout=2,
        ) as db:
            rows = db.execute(
                """
                SELECT param, value
                FROM cfg_system
                WHERE param IN (
                    'local_display',
                    'peppy_display',
                    'local_display_url',
                    'peppy_display_type'
                )
                """
            ).fetchall()

        return {param: str(value).strip() for param, value in rows}

    except sqlite3.Error as e:
        print(
            f"[HDMI Manager] Cannot read Moode database: {e}",
            flush=True,
        )
        return None


def _get_moode_display_mode():
    """Return 'webui', 'peppy', 'none' or None on error."""

    settings = _get_moode_settings()
    if settings is None:
        return None

    if "local_display" not in settings or "peppy_display" not in settings:
        print(
            "[HDMI Manager] Missing display configuration in database",
            flush=True,
        )
        return None

    webui = settings["local_display"] == "1"
    peppy = settings["peppy_display"] == "1"

    if webui and peppy:
        print(
            "[HDMI Manager] Invalid Moode configuration: "
            "WebUI and Peppy are both enabled",
            flush=True,
        )
        return "invalid"

    if webui:
        return "webui"
    if peppy:
        return "peppy"
    return "none"


def _normalize_url(url):
    """Normalize URLs for Chromium app URL comparison.

    Moode appends ?kiosk=1 to the configured local_display_url.
    This parameter is ignored when identifying the Chromium app.
    """

    parsed = urlsplit(url.strip())

    query = tuple(sorted(
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not (key.lower() == "kiosk" and value == "1")
    ))

    return (
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path.rstrip("/"),
        query,
        parsed.fragment,
    )


def _get_expected_app(mode):
    """Return the expected application identifier and optional URL."""

    settings = _get_moode_settings()
    if settings is None:
        return None

    if mode == "webui":
        # MoOde uses localhost by default, but supports a remote target URL.
        url = settings.get("local_display_url") or "http://localhost/"
        return "chromium", _normalize_url(url)

    if mode == "peppy":
        display_type = settings.get("peppy_display_type", "spectrum")
        app = "peppymeter.py" if display_type == "meter" else "spectrum.py"
        return app, None

    if mode == "invalid":
        return "any", None

    return None


def _process_matches(pid, expected, expected_url=None):
    """Check whether an X11 window PID belongs to the expected app."""

    if not pid:
        return False

    try:
        args = (Path("/proc") / str(pid) / "cmdline").read_bytes().decode(
            errors="replace"
        ).split("\0")
    except (OSError, PermissionError):
        return False

    if expected == "chromium":
        if any(arg.startswith("--type=") for arg in args):
            return False
        app_urls = [arg[len("--app="):] for arg in args if arg.startswith("--app=")]
        return any(_normalize_url(url) == expected_url for url in app_urls)

    if expected == "any":
        return any(
            arg.endswith(("peppymeter.py", "spectrum.py"))
            for arg in args
        ) or (
            any(arg.startswith("--app=") for arg in args)
            and not any(arg.startswith("--type=") for arg in args)
        )

    return any(Path(arg).name == expected for arg in args if arg)




def _has_matching_chromium_process(expected_url):
    """Check whether Chromium's main --app process uses the configured URL."""

    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            if _process_matches(int(entry.name), "chromium", expected_url):
                return True
    except OSError:
        pass

    return False

def _get_moode_window(expected_info):
    """Return the visible X11 window geometry belonging to MoOde's app."""

    if expected_info is None:
        return None
    expected, expected_url = expected_info

    env = {**os.environ, "DISPLAY": ":0"}

    try:
        tree = subprocess.run(
            ["xwininfo", "-root", "-tree"],
            capture_output=True,
            text=True,
            timeout=3,
            env=env,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None

    # Only top-level named windows are relevant; child widgets are ignored.
    window_ids = re.findall(
        r'^\s+(0x[0-9a-fA-F]+)\s+"[^"]*":', tree, re.MULTILINE
    )

    for window_id in window_ids:
        try:
            props = subprocess.run(
                ["xprop", "-id", window_id, "WM_CLASS", "_NET_WM_PID"],
                capture_output=True,
                text=True,
                timeout=2,
                env=env,
                check=True,
            ).stdout
            class_match = re.search(r'WM_CLASS\(STRING\)\s*=\s*(.*)', props)
            wm_class = class_match.group(1).lower() if class_match else ""
            pid_match = re.search(r"_NET_WM_PID\(CARDINAL\)\s*=\s*(\d+)", props)

            if expected == "any":
                if not pid_match or not _process_matches(
                    int(pid_match.group(1)), expected, expected_url
                ):
                    continue
            elif expected in ("spectrum.py", "peppymeter.py"):
                # SDL/Pygame identifies its window with the script name.
                # Some SDL builds do not publish _NET_WM_PID, so WM_CLASS
                # is also a valid identifier for these dedicated apps.
                if expected.lower() not in wm_class:
                    continue
                if pid_match and not _process_matches(
                    int(pid_match.group(1)), expected, expected_url
                ):
                    continue
            else:
                # Chromium's top-level window may not publish _NET_WM_PID
                # In that case, identify the window by its Chromium WM_CLASS and verify
                # separately that the matching --app=URL process is running.
                if "chromium-browser" not in wm_class:
                    continue

                pid_matches = (
                    bool(pid_match)
                    and _process_matches(
                        int(pid_match.group(1)), expected, expected_url
                    )
                )
                if not pid_matches and not _has_matching_chromium_process(expected_url):
                    continue

            info = subprocess.run(
                ["xwininfo", "-id", window_id],
                capture_output=True,
                text=True,
                timeout=2,
                env=env,
                check=True,
            ).stdout

            if "Map State: IsViewable" not in info:
                continue

            geometry = {}
            for key, pattern in (
                ("x", r"Absolute upper-left X:\s*(-?\d+)"),
                ("y", r"Absolute upper-left Y:\s*(-?\d+)"),
                ("width", r"Width:\s*(\d+)"),
                ("height", r"Height:\s*(\d+)"),
            ):
                match = re.search(pattern, info)
                if not match:
                    break
                geometry[key] = int(match.group(1))

            if len(geometry) == 4:
                return window_id, tuple(geometry[k] for k in ("x", "y", "width", "height"))

        except (OSError, subprocess.SubprocessError):
            continue

    return None


def _wait_for_moode_display(mode, timeout=30):
    """Wait for MoOde's actual X11 app window to become stable and visible."""

    deadline = time.monotonic() + timeout
    expected_info = _get_expected_app(mode)
    if expected_info is None:
        print(
            f"[HDMI Manager] Cannot determine expected app for mode: {mode}",
            flush=True,
        )
        return False

    previous_window = None
    stable_checks = 0
    required_stable_checks = 3

    print(
        f"[HDMI Manager] Waiting for Moode display: {mode}",
        flush=True,
    )

    while time.monotonic() < deadline:
        service_active = subprocess.run(
            ["systemctl", "is-active", "--quiet", "localdisplay.service"],
            check=False,
            timeout=2,
        ).returncode == 0

        x_available = subprocess.run(
            ["xdpyinfo"],
            env={**os.environ, "DISPLAY": ":0"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=2,
        ).returncode == 0

        window = _get_moode_window(expected_info) if service_active and x_available else None

        if window is not None and window == previous_window:
            stable_checks += 1
        elif window is not None:
            previous_window = window
            stable_checks = 1
        else:
            previous_window = None
            stable_checks = 0

        if stable_checks >= required_stable_checks:
            # Give the display application a short moment after its geometry
            # has settled before creating the OliPi overlay.
            time.sleep(1.0)
            print(
                f"[HDMI Manager] Moode display ready: {mode} "
                f"(window={window[0]}, geometry={window[1]})",
                flush=True,
            )
            return True

        time.sleep(0.5)

    print(
        f"[HDMI Manager] Timeout waiting for Moode display: {mode}",
        flush=True,
    )
    return False


def _get_screen_size():
    """Get the current X11 screen dimensions."""

    display = os.environ.get("DISPLAY", ":0")

    try:
        result = subprocess.run(
            ["xrandr", "--current"],
            capture_output=True,
            text=True,
            timeout=3,
            env={**os.environ, "DISPLAY": display},
        )

        match = re.search(
            r"current\s+(\d+)\s+x\s+(\d+)",
            result.stdout,
        )

        if result.returncode == 0 and match:
            return int(match.group(1)), int(match.group(2))

    except (OSError, subprocess.TimeoutExpired):
        pass

    # Fallback: framebuffer virtual resolution
    try:
        fb_size = Path(
            "/sys/class/graphics/fb0/virtual_size"
        ).read_text().strip()

        w, h = fb_size.split(",")
        return int(w), int(h)

    except (OSError, ValueError):
        pass

    return None


def _configure_webui_overlay():
    """Configure HDMITK placement over the Moode WebUI cover."""

    screen_size = _get_screen_size()

    if screen_size is None:
        print(
            "[HDMI Manager] Cannot determine screen resolution. "
            "Using HDMITK configured dimensions.",
            flush=True,
        )
        return

    screen_w, screen_h = screen_size

    # Approximation based on measured Moode cover geometry
    width = max(160, round(screen_w * 0.38 - 32.5))
    height = width

    x = round(screen_w * 0.62 + 16)
    y = round(screen_h * 0.0506 + 11.5)

    # Keep the initial window inside the screen
    x = min(max(0, x), max(0, screen_w - width))
    y = min(max(0, y), max(0, screen_h - height))

    os.environ["OLIPI_WINDOW_WIDTH"] = str(width)
    os.environ["OLIPI_WINDOW_HEIGHT"] = str(height)
    os.environ["OLIPI_WINDOW_X"] = str(x)
    os.environ["OLIPI_WINDOW_Y"] = str(y)

    print(
        f"[HDMI Manager] WebUI overlay: "
        f"screen={screen_w}x{screen_h}, "
        f"window={width}x{height}+{x}+{y}",
        flush=True,
    )


def _launch_hdmi_transition(service_name):
    """
    Launch a display transition in an independent transient systemd unit.
    """

    script = r"""
set -u

service="$1"

restart_olipi() {
    systemctl start "$service" || true
}

trap restart_olipi EXIT

echo "[HDMI Switch] Stopping $service"
systemctl stop "$service" || exit $?

echo "[HDMI Switch] Restarting localdisplay.service"
systemctl restart localdisplay.service || {
    echo "[HDMI Switch] Failed to restart localdisplay.service"
    exit 1
}

echo "[HDMI Switch] Starting $service"
systemctl start "$service" || exit $?

trap - EXIT
"""

    command = [
        "sudo",
        "-n",
        "systemd-run",
        "--quiet",
        f"--unit={SWITCH_UNIT}",
        "--collect",
        "--property=Type=oneshot",
        "/bin/bash",
        "-c",
        script,
        "olipi-hdmi-switch",
        service_name,
    ]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode != 0:
            print(
                "[HDMI Manager] Cannot launch HDMI transition: "
                f"{result.stderr.strip()}",
                flush=True,
            )
            return False

        print(
            f"[HDMI Manager] Display transition launched for {service_name}",
            flush=True,
        )
        return True

    except (OSError, subprocess.TimeoutExpired) as e:
        print(
            f"[HDMI Manager] Display transition error: {e}",
            flush=True,
        )
        return False


def _watch_display_mode(service_name, initial_mode):
    """Monitor Moode WebUI and Peppy display configuration."""

    previous_mode = initial_mode

    print(
        f"[HDMI Manager] Display monitor started: mode={previous_mode}",
        flush=True,
    )

    while True:
        time.sleep(POLL_INTERVAL)

        current_mode = _get_moode_display_mode()

        # Ignore temporary database errors or invalid configurations
        if current_mode is None:
            continue

        if current_mode == previous_mode:
            continue

        print(
            f"[HDMI Manager] Display mode changed: "
            f"{previous_mode} -> {current_mode}",
            flush=True,
        )

        if current_mode == "none":
            # Moode stops X. HDMITK exits and systemd restarts OliPi.
            previous_mode = current_mode
            continue

        # none -> webui/peppy, or webui <-> peppy:
        # release OliPi, restart X with the new Moode configuration,
        # then start OliPi with the appropriate HDMITK geometry.
        if _launch_hdmi_transition(service_name):
            previous_mode = current_mode
        else:
            print(
                "[HDMI Manager] Transition launch failed; will retry",
                flush=True,
            )
            time.sleep(3)


def configure_hdmi(service_name=None):
    """
    Select the HDMI driver.

    """

    current_screen = get_config("screen", "current_screen", fallback="SSD1306", type=str,).upper()

    if current_screen != "HDMI":
        return

    # Clear possible overrides from a previous configuration
    for name in (
        "OLIPI_WINDOW_WIDTH",
        "OLIPI_WINDOW_HEIGHT",
        "OLIPI_WINDOW_X",
        "OLIPI_WINDOW_Y",
    ):
        os.environ.pop(name, None)


    display_mode = _get_moode_display_mode()

    display_ready = False

    if display_mode in ("webui", "peppy", "invalid"):
        display_ready = _wait_for_moode_display(display_mode)

    if display_ready:
        os.environ["OLIPI_SCREEN_DRIVER"] = "HDMITK"

        if display_mode == "webui":
            _configure_webui_overlay()

        print(
            f"[HDMI Manager] Selected driver: HDMITK "
            f"(Moode mode: {display_mode})",
            flush=True,
        )

    else:
        os.environ["OLIPI_SCREEN_DRIVER"] = "HDMI"

        if display_mode is None:
            print(
                "[HDMI Manager] Unknown Moode display state. "
                "Falling back to HDMI.",
                flush=True,
            )
        elif display_mode == "none":
            print("[HDMI Manager] Selected driver: HDMI", flush=True)
        else:
            print(
                "[HDMI Manager] Moode display not ready. "
                "Falling back to HDMI.",
                flush=True,
            )

    if service_name is None:
        print(
            "[HDMI Manager] No service name provided. "
            "Automatic display switching disabled.",
            flush=True,
        )
        return

    if not re.fullmatch(r"[A-Za-z0-9_.@:-]+\.service", service_name):
        raise ValueError(f"Invalid OliPi service name: {service_name!r}")

    monitor = threading.Thread(
        target=_watch_display_mode,
        args=(service_name, display_mode),
        name="HDMI-Display-Monitor",
        daemon=True,
    )
    monitor.start()
