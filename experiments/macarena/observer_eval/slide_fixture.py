"""Prepare an empty presentation client *only* inside a fresh local MacArena VM."""

import argparse
import asyncio
import ipaddress
import json
import os
import subprocess

from machine import guest
from scenarios import guest_command, inspect, ocr
from storage import PROJECT, sha, verify
from trial import Video, now


BUNDLE = "org.libreoffice.script"
DMG = "LibreOffice_26.8.4_MacOS_aarch64.dmg"
DIGEST = "f12ba7fd6704a3c18b0db57aeccdb6b2e7f5dd324226450866ac2c5ceaf0c5ae"


def install(env, folder):
    """Install a checked, signed distribution into this disposable guest only."""
    from desktop_env.providers.utm.provider import UTMProvider

    image = PROJECT / "runs/observer26" / DMG
    if sha(image) != DIGEST:
        raise ValueError("Unexpected guest installer digest")
    check = env.controller.execute_python_command("""
import subprocess, json, pathlib
def mac(*argv): return subprocess.check_output(argv, text=True).strip()
print(json.dumps([mac("sysctl", "-n", "hw.model"), mac("sysctl","-n","kern.hv_vmm_present"),
                  mac("ipconfig", "getifaddr", "en0"), str(pathlib.Path.home())]))
""")
    model, virtual, ip, home = json.loads(check["output"])
    address = ipaddress.IPv4Address(ip)
    hosts = folder / "known_hosts"
    if (not model.startswith("VirtualMac") or virtual != "1" or home != "/Users/" + UTMProvider.LOGIN
            or not address.is_private or address.is_loopback or not hosts.is_file()):
        raise RuntimeError("Cannot verify disposable Mac")
    # Trust only the key recorded by machine.guest for this particular clone.
    auth = dict(SSHPASS=UTMProvider.PASSWORD, HOME=os.environ["HOME"], PATH=os.environ["PATH"])
    options = [
        "-o", f"UserKnownHostsFile={hosts}", "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "StrictHostKeyChecking=yes", "-o", "PreferredAuthentications=password",
        "-o", "PubkeyAuthentication=no", "-o", "ForwardAgent=no", "-o", "ConnectTimeout=10",
    ]
    target = f"{UTMProvider.LOGIN}@{ip}"
    transfer = [
        "sshpass", "-e", "ssh", *options, "-T", target,
        f"""set -eo pipefail
[[ "$(sysctl -n hw.model)" == VirtualMac* && "$(sysctl -n kern.hv_vmm_present)" = 1 ]]
test ! -e /Applications/LibreOffice.app && test -w /Applications || exit 12
d=$(mktemp -d)
cat > "$d/office.dmg"
echo "{DIGEST}  $d/office.dmg" | shasum -a 256 -c - >/dev/null
mkdir "$d/mount"
hdiutil attach -nobrowse -readonly -mountpoint "$d/mount" "$d/office.dmg" </dev/null >/dev/null
trap 'hdiutil detach "$d/mount" >/dev/null' EXIT
/usr/bin/codesign --verify --strict "$d/mount/LibreOffice.app"
/usr/bin/ditto "$d/mount/LibreOffice.app" /Applications/LibreOffice.app
/usr/bin/codesign --verify --strict /Applications/LibreOffice.app
/usr/bin/plutil -extract CFBundleIdentifier raw /Applications/LibreOffice.app/Contents/Info.plist
/usr/bin/plutil -extract CFBundleShortVersionString raw /Applications/LibreOffice.app/Contents/Info.plist
""",
    ]
    with image.open("rb") as stream:
        copied = subprocess.run(transfer, env=auth, stdin=stream, capture_output=True, timeout=180)
    status = copied.stdout.decode().splitlines()
    if (copied.returncode or len(status) != 2 or status[0] != BUNDLE
            or not status[1].startswith("26.8.4")):
        raise RuntimeError(f"Unexpected guest app {status!r}: {copied.returncode} {copied.stderr[-260:]!r}")
    return dict(bundle=BUNDLE, version=status[1], digest=DIGEST)


async def launch(env, name):
    if name not in ("LibreOffice", "Safari"):
        raise ValueError("Unknown application")
    app = f"/Applications/{name}.app"
    cmd = ["open", app] + (["--args", "--impress"] if name == "LibreOffice" else [])
    await guest_command(env, f"import subprocess; subprocess.run({cmd!r},check=True)")


async def app_state(env, pid, window, name):
    video = Video(env, pid, window, lambda *a, **kw: None)
    async with asyncio.TaskGroup() as group:
        stream = group.create_task(video.live())
        await video.after(now())
        await launch(env, name)
        for sec in (6, 8):
            await asyncio.sleep(sec)
            view = await video.after(now())
            print(view.frame, await inspect(env), (await asyncio.to_thread(ocr, view))[:45])
        stream.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    args = parser.parse_args()
    if not args.label.isalnum():
        parser.error("New alphanumeric label required")
    verify()
    os.umask(0o077)
    folder = PROJECT / "runs/observer26" / args.label
    folder.mkdir(exist_ok=False)
    with guest(folder) as parts:
        print(install(parts[0], folder))
        asyncio.run(app_state(*parts, "LibreOffice"))
