"""
An idle browser sends only security-service traffic; page Push still works.

Firefox's background services (Remote Settings, Push, connectivity and captive
portal probes, Safe Browsing, region lookup, new tab feeds) make requests no
page asked for, seen by whoever runs the proxy. This branch permits Mozilla
Remote Settings security requests while keeping reporting and Google checks off.
Every connection goes through a logging proxy here, set by prefs so that
services outside a browser context take it too.

The media plugin downloads stay on, and the idle check turns them off to see
everything else: a page can see OpenH264 and Widevine, so they are not background
in that sense (rule no-background-traffic).

What PASS means:
    * the proxy works: a navigation reaches it, so silence means something;
    * a fresh profile left idle, with plugin updates off, contacts only the
      explicitly named security-service hosts;
    * pushManager.subscribe() still connects to the configured push server.

    python browser/tests/playwright/patches/no-background-traffic.py
"""

import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import PushSite, RefusingProxy, resolve_binary, subscribe_to_push, wait_for_push  # noqa: E402

# A build without the fix shows every background service named above within this
# long on a fresh profile.
IDLE_SECONDS = 60
CONTROL_HOST = "control.camoufox.test"
PUSH_HOST = "push.camoufox.test"
SUBSCRIBE_SECONDS = 20
SECURITY_HOSTS = {
    "firefox.settings.services.mozilla.com",
    "firefox-settings-attachments.cdn.mozilla.net",
    "content-signature-2.cdn.mozilla.net",
    "push.services.mozilla.com",
}


def launch(proxy: RefusingProxy, **prefs):
    from camoufox.sync_api import Camoufox

    port = proxy.server_address[1]
    return Camoufox(
        headless=True,
        os="linux",
        executable_path=str(resolve_binary()),
        i_know_what_im_doing=True,
        firefox_user_prefs={
            "network.proxy.type": 1,
            "network.proxy.http": "127.0.0.1",
            "network.proxy.http_port": port,
            "network.proxy.ssl": "127.0.0.1",
            "network.proxy.ssl_port": port,
            **prefs,
        },
    )


def main() -> int:
    proxy = RefusingProxy()
    with launch(proxy, **{"media.gmp-manager.updateEnabled": False}) as browser:
        page = browser.new_page()
        time.sleep(IDLE_SECONDS)
        idle = [
            seen for seen in proxy.seen
            if urlsplit(seen if "://" in seen else f"//{seen}").hostname not in SECURITY_HOSTS
        ]
        try:
            page.goto(f"http://{CONTROL_HOST}/", timeout=10_000)
        except Exception:
            pass
    control = [seen for seen in proxy.seen if CONTROL_HOST in seen]

    site = PushSite()
    proxy.seen.clear()
    with launch(proxy, **{"dom.push.serverURL": f"wss://{PUSH_HOST}/"}) as browser:
        context = browser.new_context()
        context.grant_permissions(["notifications"])
        page = context.new_page()
        page.goto(site.url)
        wait_for_push(page)
        subscribe_to_push(page)
        deadline = time.monotonic() + SUBSCRIBE_SECONDS
        while time.monotonic() < deadline and not any(PUSH_HOST in seen for seen in proxy.seen):
            time.sleep(0.2)
        after_subscribe = [seen for seen in proxy.seen if PUSH_HOST in seen]

    checks = [
        ("the proxy sees a navigation", bool(control), control),
        (f"idle for {IDLE_SECONDS} s: only security requests", not idle, idle),
        ("a subscription connects to the push server", bool(after_subscribe), after_subscribe),
    ]
    passed = True
    for label, ok, got in checks:
        print(f"  {'PASS' if ok else 'FAIL'} {label}: {got}")
        passed &= ok
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
