"""Optional real TLS transport for both web arms when guest NAT resets handshakes.

The browser retains certificate and hostname verification. The local relay only
permits CONNECT to the single public test origin. No HTTP body is inspected,
stored or replaced. The proxy setting exists only inside a disposable clone.
"""
import argparse
import asyncio
import contextlib
import ipaddress
import json
import os
from pathlib import Path

from bench import Journal, ROOT
from machine import guest
from scenarios import guest_command
from storage import sha, verify
from stream_decision.fc55 import bound_socket
from stream_decision.guest import HERE, episode
from stream_decision.isolation import verify_guest, Witness


async def relay(reader, writer, interface, ip):
    async def copy(src, dst):
        try:
            while data := await asyncio.wait_for(src.read(65536), 45):
                dst.write(data)
                await dst.drain()
        finally:
            dst.close()

    try:
        headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        if headers.split(b"\r\n")[0] != b"CONNECT www.sqlite.org:443 HTTP/1.1":
            writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            await writer.drain()
            return
        sock = await bound_socket(interface, ip)
        remote, sink = await asyncio.open_connection(sock=sock)
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(copy(reader, sink), copy(remote, writer), return_exceptions=True)
    except (OSError, ValueError, EOFError, TimeoutError):
        pass
    finally:
        writer.close()


@contextlib.asynccontextmanager
async def network(env, folder, interface, address):
    from desktop_env.providers.utm.provider import UTMProvider
    target = ipaddress.IPv4Address(await guest_command(env, """
import subprocess
print(subprocess.check_output(['ipconfig','getifaddr','en0'], text=True).strip())
"""))
    if not target.is_private or target.is_loopback or target.is_link_local:
        raise ValueError("Expected the isolated macOS guest")
    async with await asyncio.start_server(lambda r,w: relay(r,w,interface,address), "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        tunnel = await asyncio.create_subprocess_exec(
            "sshpass", "-e", "ssh", "-N", "-T", "-o", "ForwardAgent=no",
            "-o", "ExitOnForwardFailure=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password",
            "-o", "NumberOfPasswordPrompts=1", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f"UserKnownHostsFile={folder/'known_hosts'}", "-R", f"127.0.0.1:19129:127.0.0.1:{port}",
            f"{UTMProvider.LOGIN}@{target}", stdin=asyncio.subprocess.DEVNULL,
            env=dict(HOME=os.environ["HOME"], PATH=os.environ["PATH"], SSHPASS=UTMProvider.PASSWORD))
        try:
            ready = await guest_command(env, """
import subprocess,time,socket
for _ in range(40):
    try:
        with socket.create_connection(('127.0.0.1',19129),timeout=.5): break
    except OSError: time.sleep(.2)
else: raise RuntimeError("No isolated proxy")
tools=['/usr/sbin/networksetup']
services=subprocess.check_output(tools+['-listallnetworkservices'],text=True).splitlines()
net=next(s for s in services if s.startswith('Ethernet'))
subprocess.run(tools+['-setsecurewebproxy',net,'127.0.0.1','19129'],check=True,stdout=subprocess.DEVNULL)
if 'Enabled: Yes' not in subprocess.check_output(tools+['-getsecurewebproxy',net],text=True):
    raise RuntimeError("Unavailable isolated network")
print('ok')
""")
            if ready != "ok" or tunnel.returncode is not None:
                raise RuntimeError("Network fixture unavailable")
            yield
        finally:
            if tunnel.returncode is None:
                tunnel.terminate()
            await tunnel.wait()


async def web(parts, case, args, log, folder):
    async with network(parts[0], folder, args.web_interface, args.web_ipv4):
        log("network", scope="guest", origin="www.sqlite.org", protocol="CONNECT", certificate="browser")
        await episode(*parts, case, args, log)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("arm", choices=("M55", "S35"))
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--modelbest", action="store_true")
    parser.add_argument("--interface")
    parser.add_argument("--ipv4")
    parser.add_argument("--web-interface", required=True)
    parser.add_argument("--web-ipv4", required=True)
    args = parser.parse_args()
    if (not args.label.isalnum() or (args.arm == "M55") != args.modelbest
            or (args.arm == "S35") != bool(args.model_dir)):
        parser.error("Need a fresh label and the selected backend")
    args.mode, args.width = "full", 640
    os.umask(0o077)
    verify()
    case, = [s for s in json.loads((HERE/"tasks.json").read_text()) if s["id"] == "usage"]
    folder = ROOT / args.label / (args.arm+"-"+case["id"])
    folder.mkdir(parents=True, exist_ok=False)
    with (folder/"events.jsonl").open("x", buffering=1) as out:
        log = Journal(out)
        log("plan", arm=args.arm, case=case["id"], sources={p.name: sha(p) for p in sorted(HERE.iterdir())
            if p.suffix in (".py", ".cpp", ".json", ".md")}, mode=args.mode if args.arm == "S35" else "fc")
        host = Witness()
        try:
            with guest(folder) as parts:
                host.check()
                log("input_check", **parts[0].controller.verify_input())
                verify_guest(parts[0], log)
                host.check()
                asyncio.run(web(parts, case, args, log, folder))
                host.check()
        finally:
            log("host", **host.report())


if __name__ == "__main__":
    main()
