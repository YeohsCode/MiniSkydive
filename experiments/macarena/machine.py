"""Single-use macOS guest. No host desktop input or shared folders."""

import ipaddress
import json
import os
import plistlib
import socket
import subprocess
import time
import urllib.request
from contextlib import contextmanager

from environment import Environment
from storage import ARENA, HERE, PROJECT, clone


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def child(cmd, **kw):
    proc = subprocess.Popen(cmd, **kw)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def wait_ip(vm, mac):
    from desktop_env.providers.utm.provider import IPAddressResolutionError, UTMProvider

    provider = UTMProvider()
    provider.running_name = "MacArena"
    provider._mac_address = ("MacArena", mac)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if vm.poll() is not None:
            raise RuntimeError("Guest exited before DHCP")
        try:
            ip = provider._get_dhcp_ip_address("MacArena", seconds_to_wait=2)
        except (IPAddressResolutionError, FileNotFoundError, PermissionError):
            try:
                ip = provider._get_arp_ip_address("MacArena")
            except (IPAddressResolutionError, subprocess.CalledProcessError):
                time.sleep(2)
                continue
        addr = ipaddress.IPv4Address(ip)
        if not addr.is_private or addr.is_loopback or addr.is_link_local:
            raise RuntimeError("Invalid guest IP")
        try:
            with socket.create_connection((ip, 22), timeout=3) as conn:
                if conn.recv(16).startswith(b"SSH-"):
                    return ip
        except OSError:
            pass
        time.sleep(2)
    raise TimeoutError("MacArena guest SSH unavailable")


@contextmanager
def guest(folder, *, private_desktop=False):
    from desktop_env.providers.utm.provider import UTMProvider

    binary = PROJECT / ".local/macarena-bin" / ("desk-guest" if private_desktop else "guest")
    with (
        clone() as path,
        (folder / "boot.log").open("w", buffering=1) as log,
        child([binary, path], stdout=log, stderr=subprocess.STDOUT) as vm,
    ):
        mac = plistlib.loads((path / "config.plist").read_bytes())["Network"][0][
            "MacAddress"
        ]
        ip = wait_ip(vm, mac)
        (window,) = [
            int(row.split()[1])
            for row in (folder / "boot.log").read_text().splitlines()
            if row.startswith("display ")
        ]
        if private_desktop and f"private-surface {window}" not in (folder / "boot.log").read_text().splitlines():
            raise RuntimeError("Missing private surface")
        if private_desktop:
            # SSH can announce itself before the fresh clone's login service is ready.
            time.sleep(3)
        print("VM ready", vm.pid, window, flush=True)
        options = [
            "-o",
            f"UserKnownHostsFile={folder / 'known_hosts'}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "PreferredAuthentications=password",
            "-o",
            "NumberOfPasswordPrompts=1",
            "-o",
            "ForwardAgent=no",
        ]
        peer = f"{UTMProvider.LOGIN}@{ip}"
        auth = {
            "SSHPASS": UTMProvider.PASSWORD,
            "HOME": os.environ["HOME"],
            "PATH": os.environ["PATH"],
        }
        ssh = ["sshpass", "-e", "ssh", *options]
        identity = subprocess.check_output(
            [*ssh, peer, "id -un; sysctl -n hw.model; sysctl -n kern.hv_vmm_present"],
            env=auth,
            timeout=30,
            stderr=log,
            text=True,
        ).splitlines()
        if (
            len(identity) != 3
            or identity[0] != UTMProvider.LOGIN
            or not identity[1].startswith("VirtualMac")
            or identity[-1] != "1"
        ):
            raise RuntimeError("Not the disposable macOS guest")
        subprocess.run(
            [*ssh, peer, 'mkdir -p "$HOME/vm_files/server"'],
            env=auth,
            check=True,
            timeout=30,
            stderr=log,
        )
        subprocess.run(
            [
                "sshpass",
                "-e",
                "scp",
                *options,
                ARENA / "vm_files/server/main.py",
                HERE / "service.py",
                HERE / "prepare-guest.sh",
                peer + ":vm_files/server/",
            ],
            env=auth,
            check=True,
            timeout=90,
            stdout=log,
            stderr=log,
        )
        local = port()
        remote = 18183
        cmd = [
            *ssh,
            "-T",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"127.0.0.1:{local}:127.0.0.1:{remote}",
            peer,
            f"bash -l vm_files/server/prepare-guest.sh {remote}",
        ]
        with child(
            cmd,
            env=auth,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        ) as server:
            for _ in range(150):
                if server.poll() is not None or vm.poll() is not None:
                    raise RuntimeError("MacArena guest service exited, see boot.log")
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{local}/screenshot", timeout=3
                    ) as response:
                        size = json.load(response)
                    break
                except (OSError, ValueError):
                    time.sleep(2)
            else:
                raise TimeoutError("No guest service")
            dimensions = (1280, 800) if private_desktop else (1920, 1200)
            if (size["width"], size["height"]) != dimensions:
                raise RuntimeError(f"Unexpected guest display {size}")
            env = Environment(local, folder / "cache", dimensions=dimensions)
            yield env, vm.pid, window
