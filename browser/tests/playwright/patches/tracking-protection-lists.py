"""A fresh profile has the tracking-protection lists without touching the network.

Stock Firefox's Enhanced Tracking Protection (standard) blocks known
fingerprinting and cryptomining scripts by checking each load against the
URL-classifier tables. Without the tables nothing is blocked, so a page sees a
fingerprinting script load that stock Firefox would have refused. Camoufox
bundles them (scripts/remote_settings.py) for offline startup, while allowing
normal online Mozilla security-list updates and blocked-URI checks.
Google-backed phishing, malware and download checks stay off without an API key.

Every proxy pref points at a closed port here, so a table that shows up came
from the build.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from helpers import Marionette, free_port, marionette_args, marionette_env, resolve_binary

TABLES = ("base-fingerprinting-track-digest256", "base-cryptomining-track-digest256")

PROBE = """
const [tables, timeout] = arguments;
const done = arguments[arguments.length - 1];
const { Utils } = ChromeUtils.importESModule("resource://services-settings/Utils.sys.mjs");
const { AppConstants } = ChromeUtils.importESModule("resource://gre/modules/AppConstants.sys.mjs");
const db = Cc["@mozilla.org/url-classifier/dbservice;1"].getService(Ci.nsIUrlClassifierDBService);
const deadline = Date.now() + timeout;
function check() {
  db.getTables(list => {
    const have = list.split("\\n").filter(Boolean).map(line => line.split(";")[0]);
    if (!tables.every(t => have.includes(t)) && Date.now() < deadline) {
      setTimeout(check, 500);
      return;
    }
    const protections = Object.fromEntries(
      ["blockedURIs", "downloads", "downloads.remote", "malware", "phishing"].map(name => [
        name, Services.prefs.getBoolPref(`browser.safebrowsing.${name}.enabled`)
      ])
    );
    done({
      skipRemote: Utils.shouldSkipRemoteActivity, server: Utils.SERVER_URL,
      tables: have, protections, engineVersion: Services.appinfo.version,
      platformVersion: Services.appinfo.platformVersion, displayVersion: AppConstants.MOZ_APP_VERSION_DISPLAY,
    });
  });
}
check();
"""


def main() -> int:
    binary = resolve_binary()
    port = free_port()
    with tempfile.TemporaryDirectory(prefix="camoufox-etp-") as tmp:
        closed = free_port()
        # Inspect product defaults, not Marionette's automation-only overrides.
        prefs = {"marionette.port": port, "remote.prefs.recommended": False,
                 "network.proxy.type": 1, "network.proxy.http": "127.0.0.1",
                 "network.proxy.http_port": closed, "network.proxy.ssl": "127.0.0.1",
                 "network.proxy.ssl_port": closed}
        (Path(tmp) / "user.js").write_text(
            "".join(f"user_pref({json.dumps(k)}, {json.dumps(v)});\n" for k, v in prefs.items()),
            encoding="utf-8")
        with tempfile.TemporaryFile(mode="w+") as log:
            proc = subprocess.Popen(
                [str(binary), "--headless", "--no-remote", "--profile", tmp,
                 *marionette_args(), "about:blank"],
                stdout=log, stderr=subprocess.STDOUT, env=marionette_env(),
            )
            client = None
            try:
                client = Marionette(port, timeout=120)
                client.call("WebDriver:SetTimeouts", {"script": 90000})
                result = client.call("WebDriver:ExecuteAsyncScript", {
                    "script": PROBE, "args": [list(TABLES), 60000],
                })["value"]
            finally:
                if client:
                    client.call("Marionette:Quit", {"flags": ["eForceQuit"]})
                    client.close()
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                log.seek(0)
                output = log.read()

    print(f"  Remote Settings server : {result['server']}")
    print(f"  remote activity skipped: {result['skipRemote']}")
    print(f"  classifier tables      : {len(result['tables'])}")
    failures = []
    if result["engineVersion"] != result["platformVersion"]:
        failures.append(
            f"internal version {result['engineVersion']} differs from engine {result['platformVersion']}"
        )
    if result["displayVersion"] != result["platformVersion"]:
        failures.append(
            f"display version {result['displayVersion']} changes protection-list filters for {result['platformVersion']}"
        )
    if result["skipRemote"] or not result["server"].startswith("https://"):
        failures.append("live Remote Settings security updates are disabled")
    expected = {"blockedURIs": True, "downloads": False, "downloads.remote": False,
                "malware": False, "phishing": False}
    for name, enabled in expected.items():
        if result["protections"][name] != enabled:
            failures.append(f"{name} is {result['protections'][name]}, expected {enabled}")
    missing = [t for t in TABLES if t not in result["tables"]]
    if missing:
        failures.append(f"no {', '.join(missing)} after 60 s")
    for failure in failures:
        print(f"FAIL: {failure}")
    if failures:
        print(output)
        return 1
    print("PASS: offline tracking lists, blocked-URI checks, and live Mozilla security updates; Google checks off.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
