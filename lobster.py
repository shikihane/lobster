#!/usr/bin/env python3
"""
Lobster WiFi Portal - WiFi monitor + config HTTP API for Radxa board.
Single process, Python 3.9 stdlib only. Runs as systemd service.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
WIFI_IFACE = "wlan0"
AP_CON_NAME = "lobster-ap"
AP_PASSWORD = "88888888"
WIFI_CHECK_INTERVAL = 5      # seconds between WiFi checks
WIFI_CHECK_TIMEOUT = 60      # total seconds to wait for WiFi
API_PORT = 8899
OPENCLAW_PORT = 18790
DEFAULT_WATCHDOG_TIMEOUT = 300   # 5 minutes
MAX_WATCHDOG_TIMEOUT = 1800      # 30 minutes

# ---------------------------------------------------------------------------
# Global state
# ---------------------------------------------------------------------------
state = {
    "mode": "unknown",         # "ap", "sta", "switching"
    "prev_connection": None,   # connection name before AP switch
    "watchdog_deadline": None, # timestamp when watchdog expires
    "watchdog_timeout": 0,     # original timeout value
}
state_lock = threading.Lock()
shutdown_event = threading.Event()


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)


# ---------------------------------------------------------------------------
# Command executor
# ---------------------------------------------------------------------------
def run_cmd(args, **kwargs):
    """Run a command, log everything, return CompletedProcess."""
    cmd_str = " ".join(args)
    log(f"RUN: {cmd_str}")
    try:
        r = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            **kwargs,
        )
    except subprocess.TimeoutExpired:
        log(f"TIMEOUT (30s): {cmd_str}")
        return None

    if r.returncode == 0:
        log(f"OK (exit 0)")
    else:
        log(f"FAIL (exit {r.returncode})")

    for line in (r.stdout or "").strip().splitlines():
        log(f"  stdout: {line}")
    for line in (r.stderr or "").strip().splitlines():
        log(f"  stderr: {line}")

    return r


# ---------------------------------------------------------------------------
# nmcli helpers
# ---------------------------------------------------------------------------
def get_machine_id_tail(n=4):
    try:
        with open("/etc/machine-id") as f:
            return f.read().strip()[-n:]
    except Exception:
        return "0000"


def get_ap_ssid():
    return f"大龙虾_{get_machine_id_tail()}"


def is_wifi_connected():
    r = run_cmd(["nmcli", "-t", "-f", "DEVICE,STATE", "device", "status"])
    if r is None:
        return False
    for line in r.stdout.strip().splitlines():
        parts = line.split(":")
        if len(parts) >= 2 and parts[0] == WIFI_IFACE and parts[1] == "connected":
            return True
    return False


def get_current_connection():
    """Return the active connection name on WIFI_IFACE, or None."""
    r = run_cmd(["nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active"])
    if r is None:
        return None
    for line in r.stdout.strip().splitlines():
        parts = line.split(":")
        if len(parts) >= 2 and parts[1] == WIFI_IFACE:
            return parts[0]
    return None


def get_wifi_ip():
    r = run_cmd(["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", WIFI_IFACE])
    if r is None:
        return None
    for line in r.stdout.strip().splitlines():
        # format: IP4.ADDRESS[1]:192.168.31.65/24
        if "IP4.ADDRESS" in line:
            addr = line.split(":", 1)[-1].split("/")[0]
            return addr
    return None


def get_current_ssid():
    r = run_cmd([
        "nmcli", "-t", "-f", "GENERAL.CONNECTION", "device", "show", WIFI_IFACE
    ])
    if r is None:
        return None
    for line in r.stdout.strip().splitlines():
        if "GENERAL.CONNECTION" in line:
            return line.split(":", 1)[-1]
    return None


def get_hostname():
    try:
        return socket.gethostname()
    except Exception:
        return "unknown"


def scan_wifi():
    """Scan and return list of WiFi networks."""
    run_cmd(["nmcli", "device", "wifi", "rescan", "ifname", WIFI_IFACE])
    time.sleep(2)
    r = run_cmd([
        "nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY",
        "device", "wifi", "list", "ifname", WIFI_IFACE,
    ])
    if r is None or r.returncode != 0:
        return []

    seen = set()
    networks = []
    for line in r.stdout.strip().splitlines():
        parts = line.split(":")
        if len(parts) < 3:
            continue
        ssid = parts[0].strip()
        if not ssid or ssid in seen:
            continue
        seen.add(ssid)
        try:
            sig = int(parts[1])
        except ValueError:
            sig = 0
        networks.append({
            "ssid": ssid,
            "signal": sig,
            "security": parts[2].strip(),
        })
    networks.sort(key=lambda x: x["signal"], reverse=True)
    return networks


def start_ap():
    """Start AP hotspot. Returns True on success."""
    ssid = get_ap_ssid()
    log(f"Starting AP: {ssid}")
    r = run_cmd([
        "nmcli", "device", "wifi", "hotspot",
        "ifname", WIFI_IFACE,
        "con-name", AP_CON_NAME,
        "ssid", ssid,
        "password", AP_PASSWORD,
    ])
    if r is not None and r.returncode == 0:
        # Disable IPv6 to speed up client DHCP negotiation
        run_cmd(["nmcli", "connection", "modify", AP_CON_NAME,
                 "ipv6.method", "disabled"])
        # Re-apply settings (non-critical if fails, AP already running)
        rr = run_cmd(["nmcli", "connection", "up", AP_CON_NAME])
        if rr is None or rr.returncode != 0:
            log("Warning: could not re-apply AP settings, AP still running")
        with state_lock:
            state["mode"] = "ap"
        log(f"AP started: {ssid} / {AP_PASSWORD}")
        log(f"Gateway: 10.42.0.1")
        return True
    else:
        log("AP start FAILED")
        return False


def stop_ap():
    """Stop AP hotspot."""
    log("Stopping AP")
    run_cmd(["nmcli", "connection", "down", AP_CON_NAME])
    run_cmd(["nmcli", "connection", "delete", AP_CON_NAME])


def connect_wifi(ssid, password):
    """
    Connect to WiFi. Returns (success, ip, message).
    On failure, rolls back to previous state.
    """
    with state_lock:
        prev_mode = state["mode"]
        prev_conn = state.get("prev_connection") or get_current_connection()

    log(f"Connecting to WiFi: {ssid} (prev_mode={prev_mode}, prev_conn={prev_conn})")

    with state_lock:
        state["mode"] = "switching"

    r = run_cmd([
        "nmcli", "device", "wifi", "connect", ssid,
        "password", password,
        "ifname", WIFI_IFACE,
    ])

    if r is not None and r.returncode == 0:
        # Success
        time.sleep(2)
        ip = get_wifi_ip()
        log(f"WiFi connected: {ssid}, IP: {ip}")

        # If we were in AP mode, clean up AP connection
        if prev_mode == "ap":
            run_cmd(["nmcli", "connection", "delete", AP_CON_NAME])

        with state_lock:
            state["mode"] = "sta"
            state["prev_connection"] = ssid
            state["watchdog_deadline"] = None

        return True, ip, f"Connected to {ssid}"

    # Failure - MUST rollback
    log(f"WiFi connect FAILED, rolling back to {prev_mode}")

    if prev_mode == "ap":
        # Restart AP
        ok = start_ap()
        if not ok:
            log("CRITICAL: AP restart also failed!")
            # Last resort: try connecting to any saved connection
            _try_any_saved_connection()
    else:
        # Reconnect to previous WiFi
        if prev_conn:
            rr = run_cmd(["nmcli", "connection", "up", prev_conn])
            if rr is None or rr.returncode != 0:
                log(f"Rollback to {prev_conn} failed, trying AP as fallback")
                start_ap()
            else:
                with state_lock:
                    state["mode"] = "sta"
        else:
            log("No previous connection to rollback to, starting AP")
            start_ap()

    stderr = (r.stderr if r else "Unknown error").strip()
    return False, None, f"Connection failed: {stderr}"


def _try_any_saved_connection():
    """Last resort: try to bring up any saved WiFi connection."""
    log("Attempting to connect to ANY saved WiFi...")
    r = run_cmd(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"])
    if r is None:
        return
    for line in r.stdout.strip().splitlines():
        parts = line.split(":")
        if len(parts) >= 2 and "wireless" in parts[1]:
            name = parts[0]
            if name == AP_CON_NAME:
                continue
            log(f"Trying saved connection: {name}")
            rr = run_cmd(["nmcli", "connection", "up", name])
            if rr is not None and rr.returncode == 0:
                with state_lock:
                    state["mode"] = "sta"
                log(f"Connected to saved WiFi: {name}")
                return
    # Nothing worked, try AP as absolute last resort
    log("All saved connections failed, starting AP")
    start_ap()


def switch_to_ap(timeout=DEFAULT_WATCHDOG_TIMEOUT):
    """Manually switch to AP mode with watchdog. Returns (success, message)."""
    timeout = min(timeout, MAX_WATCHDOG_TIMEOUT)

    with state_lock:
        if state["mode"] == "ap":
            return True, "Already in AP mode"
        prev_conn = get_current_connection()
        state["prev_connection"] = prev_conn

    log(f"Manual AP switch requested (timeout={timeout}s, prev={prev_conn})")

    ok = start_ap()
    if not ok:
        # AP failed, reconnect to previous
        log("AP start failed, reconnecting to previous WiFi")
        if prev_conn:
            run_cmd(["nmcli", "connection", "up", prev_conn])
        with state_lock:
            state["mode"] = "sta"
        return False, "AP start failed, stayed on WiFi"

    with state_lock:
        state["watchdog_deadline"] = time.time() + timeout
        state["watchdog_timeout"] = timeout

    return True, f"AP mode active, auto-revert in {timeout}s"


def switch_to_sta():
    """Manually switch back to STA mode. Returns (success, message)."""
    with state_lock:
        prev_conn = state.get("prev_connection")
        state["watchdog_deadline"] = None

    if not prev_conn:
        return False, "No previous WiFi connection to restore"

    log(f"Manual STA switch: reconnecting to {prev_conn}")
    stop_ap()

    r = run_cmd(["nmcli", "connection", "up", prev_conn])
    if r is not None and r.returncode == 0:
        with state_lock:
            state["mode"] = "sta"
        ip = get_wifi_ip()
        return True, f"Reconnected to {prev_conn} ({ip})"

    # Reconnect failed, restart AP to avoid lockout
    log(f"Reconnect to {prev_conn} failed, restarting AP to avoid lockout")
    start_ap()
    return False, f"Failed to reconnect to {prev_conn}, AP restored"


def reset_watchdog():
    """Reset watchdog timer when API is accessed."""
    with state_lock:
        if state["watchdog_deadline"] is not None:
            state["watchdog_deadline"] = time.time() + state["watchdog_timeout"]


# ---------------------------------------------------------------------------
# Watchdog thread
# ---------------------------------------------------------------------------
def watchdog_loop():
    """Background thread: auto-revert AP test mode on timeout."""
    while not shutdown_event.is_set():
        with state_lock:
            deadline = state["watchdog_deadline"]
            prev_conn = state.get("prev_connection")

        if deadline is not None and time.time() > deadline:
            log("WATCHDOG: timeout reached, reverting to STA")
            with state_lock:
                state["watchdog_deadline"] = None
            if prev_conn:
                stop_ap()
                r = run_cmd(["nmcli", "connection", "up", prev_conn])
                if r is not None and r.returncode == 0:
                    with state_lock:
                        state["mode"] = "sta"
                    log(f"WATCHDOG: reverted to {prev_conn}")
                else:
                    log("WATCHDOG: revert failed, restarting AP")
                    start_ap()

        shutdown_event.wait(5)


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------
class APIHandler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        # Suppress default access log, use our own
        pass

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json_response(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._cors_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    def do_GET(self):
        reset_watchdog()

        if self.path == "/api/status":
            self._handle_status()
        elif self.path == "/api/scan":
            self._handle_scan()
        else:
            self._json_response(404, {"error": "Not found"})

    def do_POST(self):
        reset_watchdog()

        content_len = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_len) if content_len > 0 else b""
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._json_response(400, {"error": "Invalid JSON"})
            return

        if self.path == "/api/connect":
            self._handle_connect(data)
        elif self.path == "/api/mode":
            self._handle_mode(data)
        else:
            self._json_response(404, {"error": "Not found"})

    def _handle_status(self):
        with state_lock:
            mode = state["mode"]
            deadline = state["watchdog_deadline"]

        watchdog_remaining = None
        if deadline is not None:
            watchdog_remaining = max(0, int(deadline - time.time()))

        resp = {
            "mode": mode,
            "ssid": get_current_ssid(),
            "ip": get_wifi_ip(),
            "hostname": get_hostname(),
            "ap_ssid": get_ap_ssid(),
            "ap_gateway": "10.42.0.1" if mode == "ap" else None,
            "openclaw_port": OPENCLAW_PORT,
        }
        if watchdog_remaining is not None:
            resp["watchdog_remaining"] = watchdog_remaining

        self._json_response(200, resp)

    def _handle_scan(self):
        networks = scan_wifi()
        self._json_response(200, {"networks": networks})

    def _handle_connect(self, data):
        ssid = data.get("ssid", "").strip()
        password = data.get("password", "").strip()
        if not ssid:
            self._json_response(400, {"error": "SSID is required"})
            return

        # Run connect in a thread so we can respond before network changes
        # But actually we need to return the result, so do it synchronously.
        # The client should handle the connection drop gracefully.
        success, ip, message = connect_wifi(ssid, password)
        resp = {
            "success": success,
            "ip": ip,
            "message": message,
            "hostname": get_hostname(),
            "openclaw_port": OPENCLAW_PORT,
        }
        self._json_response(200, resp)

    def _handle_mode(self, data):
        mode = data.get("mode", "").strip()
        if mode == "ap":
            timeout = data.get("timeout", DEFAULT_WATCHDOG_TIMEOUT)
            try:
                timeout = int(timeout)
            except (ValueError, TypeError):
                timeout = DEFAULT_WATCHDOG_TIMEOUT
            ok, msg = switch_to_ap(timeout)
            self._json_response(200, {"success": ok, "message": msg})
        elif mode == "sta":
            ok, msg = switch_to_sta()
            self._json_response(200, {"success": ok, "message": msg})
        else:
            self._json_response(400, {"error": "mode must be 'ap' or 'sta'"})


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def signal_handler(signum, frame):
    log(f"Received signal {signum}, shutting down...")
    shutdown_event.set()


def cleanup_stale():
    """Phase 0: Clean up stale state from previous runs."""
    log("Phase 0: Cleaning up stale state...")

    # 1. Kill any previous lobster.py still holding the port
    try:
        test_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        test_sock.settimeout(1)
        result = test_sock.connect_ex(("127.0.0.1", API_PORT))
        test_sock.close()
        if result == 0:
            log(f"Port {API_PORT} is in use, killing previous process...")
            run_cmd(["fuser", "-k", f"{API_PORT}/tcp"])
            time.sleep(2)
    except Exception:
        pass

    # 2. Remove stale lobster-ap connection (from a previous crash during AP mode)
    r = run_cmd(["nmcli", "-t", "-f", "NAME", "connection", "show"])
    if r and AP_CON_NAME in r.stdout:
        log(f"Found stale '{AP_CON_NAME}' connection, removing...")
        run_cmd(["nmcli", "connection", "down", AP_CON_NAME])
        run_cmd(["nmcli", "connection", "delete", AP_CON_NAME])

    # 3. Write PID file for external tools
    pid_file = "/tmp/lobster.pid"
    try:
        with open(pid_file, "w") as f:
            f.write(str(os.getpid()))
        log(f"PID {os.getpid()} written to {pid_file}")
    except Exception as e:
        log(f"Warning: could not write PID file: {e}")

    log("Cleanup done")


def main():
    log("=" * 50)
    log("Lobster WiFi Portal starting")
    log(f"Hostname: {get_hostname()}")
    log(f"AP SSID: {get_ap_ssid()}")
    log(f"API port: {API_PORT}")
    log("=" * 50)

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Phase 0: Cleanup stale state
    cleanup_stale()

    # Phase 1: WiFi check
    log("Phase 1: Checking WiFi connection...")
    connected = False
    elapsed = 0
    while elapsed < WIFI_CHECK_TIMEOUT:
        if is_wifi_connected():
            ip = get_wifi_ip()
            ssid = get_current_ssid()
            log(f"WiFi connected: {ssid} ({ip})")
            with state_lock:
                state["mode"] = "sta"
                state["prev_connection"] = get_current_connection()
            connected = True
            break
        log(f"Not connected, waiting... ({elapsed}/{WIFI_CHECK_TIMEOUT}s)")
        time.sleep(WIFI_CHECK_INTERVAL)
        elapsed += WIFI_CHECK_INTERVAL

    # Phase 2: AP mode if needed
    if not connected:
        log(f"Phase 2: No WiFi after {WIFI_CHECK_TIMEOUT}s, starting AP")
        if not start_ap():
            log("CRITICAL: AP start failed on boot, retrying in 10s...")
            time.sleep(10)
            if not start_ap():
                log("CRITICAL: AP start failed twice, continuing without network")
                with state_lock:
                    state["mode"] = "unknown"

    # Phase 3: HTTP API (always runs)
    log(f"Phase 3: Starting HTTP API on 127.0.0.1:{API_PORT}")

    # Start watchdog thread
    watchdog_thread = threading.Thread(target=watchdog_loop, daemon=True)
    watchdog_thread.start()

    server = HTTPServer(("127.0.0.1", API_PORT), APIHandler)
    server.timeout = 2  # So we can check shutdown_event

    log("API server ready")

    while not shutdown_event.is_set():
        server.handle_request()

    # Cleanup
    log("Shutting down...")
    server.server_close()

    with state_lock:
        if state["mode"] == "ap":
            log("Cleaning up AP connection...")
            stop_ap()
            # Try to reconnect to saved WiFi
            prev = state.get("prev_connection")
            if prev:
                run_cmd(["nmcli", "connection", "up", prev])

    log("Goodbye")


if __name__ == "__main__":
    main()
