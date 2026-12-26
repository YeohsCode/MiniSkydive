"""Read-only evidence for new guest presentations. No generation or GUI input."""

import base64
import hashlib
import json
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

# Only consider user-writable destinations inside the disposable guest. Parse
# only small, newly created presentation packages and never extract ZIP paths.
SCAN = """
import pathlib, json, hashlib
home = pathlib.Path.home()
paths = []
unavailable = {}
for folder in (home, home / 'Desktop', home / 'Documents', home / 'Downloads', pathlib.Path('/private/tmp')):
    try:
        entries = list(folder.iterdir())
    except OSError as exc:
        unavailable[folder.name] = type(exc).__name__
        continue
    for path in entries:
        if (not path.name.startswith(('.', '~')) and path.suffix.lower() in ('.pptx', '.odp', '.ppt')
                and not path.is_symlink() and path.is_file() and path.resolve().parent == folder):
            paths.append(path)
paths = sorted(set(paths))
"""


def document_path(state):
    parsed = urlsplit(state.get("document", ""))
    path = PurePosixPath(unquote(parsed.path))
    if (parsed.scheme != "file" or parsed.netloc or ".." in path.parts
            or path.suffix.lower() not in {".pptx", ".odp", ".ppt"}
            or not path.is_relative_to("/Users/admin") or path.name.startswith((".", "~"))
            or path.name not in state.get("title", "")):
        return None
    return path


async def inventory(env):
    from scenarios import guest_command

    return json.loads(await guest_command(env, SCAN + """
print(json.dumps(dict(unavailable=unavailable,files=[
    dict(name=p.name, parent=p.parent.name, size=p.stat().st_size, modified=p.stat().st_mtime,
         created=p.stat().st_birthtime) for p in paths])))
"""))


async def inspect_file(env, state):
    """A visible file URL can have readable metadata even if listing is denied."""
    from scenarios import guest_command

    path = document_path(state)
    if path is None:
        return None
    return json.loads(await guest_command(env, f"""
import json, os, stat, time
try:
    s = os.stat({str(path)!r}, follow_symlinks=False)
    result = dict(regular=stat.S_ISREG(s.st_mode), size=s.st_size,
                  birth=s.st_birthtime, modified=s.st_mtime, guest_time=time.time())
except OSError as exc:
    result = dict(error=type(exc).__name__)
print(json.dumps(result))
"""))


def read_pages(data):
    with ZipFile(BytesIO(data)) as archive:
        if len(archive.infolist()) > 3000 or sum(x.file_size for x in archive.infolist()) > 96 * 1024**2:
            raise ValueError("Oversized archive")
        names = set(archive.namelist())

        def read(name):
            content = archive.read(name)
            if len(content) > 8 * 1024**2 or b'<!ENTITY' in content.upper():
                raise ValueError("Invalid page XML")
            return ET.fromstring(content)

        if "ppt/presentation.xml" in names:
            order = read("ppt/presentation.xml").findall("./{*}sldIdLst/{*}sldId")
            rels = {r.attrib["Id"]: r.attrib["Target"] for r in read("ppt/_rels/presentation.xml.rels")
                    if r.attrib.get("Type", "").endswith("/slide") and r.get("TargetMode") != "External"}
            pages = []
            for node in order:
                key = next(v for k, v in node.attrib.items() if k.endswith("}id"))
                name = rels[key]
                slide = read(name[1:] if name.startswith("/") else "ppt/" + name)
                pages.append(dict(
                    shapes=["".join(t.text or "" for t in sp.findall(".//{*}t"))
                            for sp in slide.findall(".//{*}sp") if sp.find(".//{*}t") is not None],
                    pictures=len(slide.findall(".//{*}pic")),
                    hidden=slide.get("show") in {"0", "false"},
                ))
            return "pptx", pages
        if "content.xml" in names:
            return "odp", [dict(
                shapes=["".join(p.itertext()) for p in page.findall(".//{*}p")],
                pictures=len(page.findall(".//{*}image")),
            ) for page in read("content.xml").findall(".//{*}presentation/{*}page")]
        raise ValueError("Unknown presentation format")


async def collect(env, folder, log, recorded):
    from scenarios import guest_command

    log("saved_files", **recorded)
    for i, item in enumerate(recorded["files"]):
        if not 0 < item["size"] <= 16 * 1024**2 or i >= 4:
            log("unread", index=i)
            continue
        payload = await guest_command(env, SCAN + f"""
import base64
p = paths[{i}]
if (p.name != {item["name"]!r} or p.parent.name != {item["parent"]!r} or
    p.stat().st_size != {item["size"]} or p.stat().st_mtime != {item["modified"]!r}):
    raise RuntimeError('File changed')
data = p.read_bytes()
print(hashlib.sha256(data).hexdigest(), base64.b64encode(data).decode('ascii'))
""")
        checksum, data = payload.split()
        content = base64.b64decode(data, validate=True)
        if len(content) != item["size"] or hashlib.sha256(content).hexdigest() != checksum:
            raise ValueError("File changed during transfer")
        try:
            kind, pages = read_pages(content)
        except (ValueError, KeyError, StopIteration, ET.ParseError, BadZipFile) as exc:
            log("unread", index=i, reason=type(exc).__name__)
            continue
        with (folder / f"artifact-{i}.{kind}").open("xb") as out:
            out.write(content)
        log("package", index=i, kind=kind, pages=pages, digest=checksum)
