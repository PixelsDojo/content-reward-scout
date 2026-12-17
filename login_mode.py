"""LOGIN_MODE: one-time sign-in window for Content Rewards.

Starts Xvfb, a headful Chromium on the SAME persistent profile the scout uses,
shares the screen with x11vnc (password from VNC_PASSWORD) and serves noVNC
through websockify on $PORT. Never prints the password.
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

PROFILE_DIR = Path(os.getenv("PROFILE_DIR", "/data/browser-profile"))
BASE_URL = "https://contentrewards.com"
DISPLAY = ":99"
SCREEN = os.getenv("LOGIN_SCREEN", "480x900x24")  # portrait, suits a phone
VNC_PORT = 5911


def log(msg):
    print(f"[login-mode] {msg}", flush=True)


def main():
    password = os.getenv("VNC_PASSWORD", "")
    if not password:
        log("VNC_PASSWORD is not set; refusing to start an unprotected login window.")
        sys.exit(1)
    if len(password) > 8:
        log("note: classic VNC auth only uses the first 8 characters of VNC_PASSWORD.")
    port = os.getenv("PORT", "8080")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    procs = []
    w, h = SCREEN.split("x")[:2]
    procs.append(subprocess.Popen(["Xvfb", DISPLAY, "-screen", "0", SCREEN, "-ac", "-noreset"]))
    os.environ["DISPLAY"] = DISPLAY
    time.sleep(2)
    log(f"Xvfb started on {DISPLAY} ({w}x{h})")

    # Store the VNC password in a file readable only by this user (not logged).
    passfile = "/tmp/.vncpass"
    subprocess.run(["x11vnc", "-storepasswd", password, passfile],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.chmod(passfile, 0o600)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--no-first-run",
                  f"--window-size={w},{h}", "--window-position=0,0"],
            no_viewport=True,
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"could not load {BASE_URL}: {e}")
        log(f"Chromium window is up with profile {PROFILE_DIR}; page: {page.url}")

        procs.append(subprocess.Popen([
            "x11vnc", "-display", DISPLAY, "-rfbauth", passfile, "-forever", "-shared",
            "-noxdamage", "-rfbport", str(VNC_PORT), "-localhost", "-quiet"]))
        time.sleep(1)
        log("x11vnc started (password protected)")

        web = "/tmp/novnc"
        subprocess.run(["cp", "-rL", "/usr/share/novnc", web], check=False)
        Path(web, "index.html").write_text(
            '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="refresh" content="0; url=vnc.html?autoconnect=true&resize=scale&reconnect=true">'
            '<a href="vnc.html?autoconnect=true&resize=scale&reconnect=true">Open login window</a>')
        procs.append(subprocess.Popen([
            "websockify", "--web", web, f"0.0.0.0:{port}", f"localhost:{VNC_PORT}"]))
        log(f"noVNC serving on port {port}")

        stop = {"flag": False}

        def handler(signum, frame):
            stop["flag"] = True
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)

        while not stop["flag"]:
            time.sleep(2)
            if procs[-1].poll() is not None:
                log("websockify exited; shutting down")
                break
            if not ctx.pages:
                log("browser window closed; shutting down")
                break

        log("stopping; closing Chromium so the profile (login) is saved")
        try:
            ctx.close()
        except Exception as e:
            log(f"close error: {e}")
    for pr in procs:
        pr.terminate()
    log("done")


if __name__ == "__main__":
    main()
