"""Rebuild a Windows release using data only. Never run binaries from either ZIP."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

CHUNK = 1024 * 1024
MAX_BYTES = 4 * 1024 ** 3


def check(test, message):
    if not test:
        raise ValueError(message)


def sha(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def file_sha(path):
    with path.open("rb") as f:
        return sha(f)


def names(z):
    items = z.infolist()
    check(0 < len(items) <= 8192 and sum(i.file_size for i in items) <= MAX_BYTES, "ZIP size")
    check(len(items) == len({e.filename.casefold() for e in items}), "Duplicate ZIP entries")
    return set(z.namelist())


def valid(name):
    check(name and all(s and s[-1] not in ". " and not re.search(r'[\\:*?"<>|\x00-\x1f]', s)
                       and not re.match(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", s)
                       for s in name.split("/")), "Unsafe target path")
    check(not name.lower().endswith((".log", ".pdb", ".cs", ".key", ".pem", ".env", ".py",
                                    ".sqlite", ".sqlite3", ".db", ".csproj", ".ps1")), "Non-player file")


def copy_part(stream, out, count, h):
    while count:
        data = stream.read(min(count, CHUNK))
        check(bool(data), "Truncated data")
        h.update(data)
        out.write(data)
        count -= len(data)


def build_file(result, original, delta, index, entry):
    path = entry["path"]
    valid(path)
    h = hashlib.sha256()
    data = "data/" + str(index)
    done = literal = 0
    with tempfile.TemporaryFile() as src:
        if entry["base_sha256"]:
            with original.open(path) as old:
                shutil.copyfileobj(old, src, CHUNK)
            size = src.tell()
            src.seek(0)
            check(sha(src) == entry["base_sha256"], "Old file mismatch")
        else:
            size = 0
        with result.open(path, "w") as out:
            extra = delta.open(data) if data in delta.NameToInfo else None
            try:
                for kind, offset, n in entry["parts"]:
                    check(all(type(x) is int for x in (kind, offset, n))
                          and 0 < n <= entry["size"] - done and offset >= 0, "Invalid part")
                    if kind == 0:
                        check(offset + n <= size, "Invalid base offset")
                        src.seek(offset)
                        copy_part(src, out, n, h)
                    else:
                        check(kind == 1 and extra and literal == offset, "Invalid delta offset")
                        copy_part(extra, out, n, h)
                        literal += n
                    done += n
                check(extra is None or not extra.read(1), "Unused bytes")
            finally:
                if extra is not None:
                    extra.close()
        # Normalize central directory attributes across Windows and Linux.
        info = result.getinfo(path)
        info.create_system = 3
        info.external_attr = 0o100644 << 16
    check(done == entry["size"] and h.hexdigest() == entry["sha256"], "Rebuilt file mismatch")
    return data if literal else None


def verify(result, manifest, version):
    with zipfile.ZipFile(result) as z:
        found = names(z)
        check({"DeadQuiet.exe", "DeadQuiet.pck", "SHA256.json", "data_DeadQuiet_windows_x86_64/DeadQuiet.dll",
               "启动说明.txt", "ASSET_NOTICES.md", "隔离试玩.bat", f"release-notes/{version}.md"}.issubset(found), "Missing runtime")
        check(z.getinfo("SHA256.json").file_size < 8 * CHUNK, "Manifest size")
        raw = z.read("SHA256.json")
        check(hashlib.sha256(raw).hexdigest() == manifest, "Player manifest mismatch")
        files = json.loads(raw)
        check(len(files) == len(found) - 1 and
              {e["path"].replace("\\", "/") for e in files} == found - {"SHA256.json"}, "File list mismatch")
        for entry in files:
            path = entry["path"].replace("\\", "/")
            with z.open(path) as f:
                check(z.getinfo(path).file_size == entry["bytes"] and
                      sha(f) == entry["sha256"].lower(), "Public ZIP file mismatch")
        print("Manually approved manifest matches all", len(found), "files", flush=True)


def assemble(args):
    check(file_sha(args.base) == args.base_sha256 and file_sha(args.patch) == args.patch_sha256,
          "Archive hash mismatch")
    with zipfile.ZipFile(args.base) as old, zipfile.ZipFile(args.patch) as package, tempfile.TemporaryFile() as data:
        names(old)
        check(names(package) == {"update.dq", "更新说明.txt", "DeadQuietUpdate.exe"}, "Unexpected patch contents")
        with package.open("update.dq") as f:
            shutil.copyfileobj(f, data, CHUNK)
        with zipfile.ZipFile(data) as delta:
            entries = names(delta)
            check(delta.getinfo("plan.json").file_size <= 64 * CHUNK, "Excessive plan")
            plan = json.loads(delta.read("plan.json"))
            check((plan["format"], plan["game"], plan["from"], plan["to"]) ==
                  (1, "DeadQuiet", args.from_version, args.to_version), "Wrong patch")
            files = plan["files"]
            check(0 < len(files) <= 8192 and len({e["path"].casefold() for e in files}) == len(files)
                  and all(type(e["size"]) is int and 0 <= e["size"] <= 2_000_000_000 for e in files)
                  and sum(e["size"] for e in files) <= MAX_BYTES, "Invalid plan size")
            used = {"plan.json"}
            with zipfile.ZipFile(args.output, "x", zipfile.ZIP_DEFLATED, compresslevel=5) as result:
                for i, item in enumerate(files):
                    name = build_file(result, old, delta, i, item)
                    if name:
                        used.add(name)
            check(used == entries, "Unexpected data")
    verify(args.output, args.manifest_sha256, args.to_version)
    print("FULL_ZIP", args.output.name, args.output.stat().st_size, file_sha(args.output), flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for option in ("base", "patch", "output"):
        cli.add_argument("--" + option, required=True, type=Path)
    for option in ("base-sha256", "patch-sha256", "manifest-sha256", "from-version", "to-version"):
        cli.add_argument("--" + option, required=True)
    assemble(cli.parse_args())
