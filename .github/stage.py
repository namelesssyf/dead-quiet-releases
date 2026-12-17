"""Manually stage the full ZIP from a verified patch on an existing GitHub draft.

Only metadata and hashes supplied by the publisher are trusted. Nothing in either
archive is run. No tag, published asset, latest flag, or release notes are edited.
"""
from pathlib import Path
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile

REPO = "namelesssyf/dead-quiet-releases"
API = "repos/" + REPO + "/releases"
TAG = r"v(\d+\.\d+\.\d+)-(\d{8})"


def require(ok, why):
    if not ok:
        raise SystemExit(why)


def get(path):
    return json.loads(subprocess.check_output(["gh", "api", API + path]))


def asset(release, name, digest):
    files = [item for item in release["assets"] if item["name"] == name]
    require(len(files) == 1 and files[0]["state"] == "uploaded", "Missing asset: " + name)
    item = files[0]
    require(item["digest"] == "sha256:" + digest and 0 < item["size"] <= 2147483648, "Asset hash/size mismatch")
    return int(item["id"])


def download(asset_id, filename):
    with filename.open("xb") as out:
        subprocess.run(["gh", "api", API + "/assets/" + str(asset_id), "-H",
                        "Accept: application/octet-stream"], check=True, stdout=out)


def upload(release_id, path):
    # The host, repository and MIME type are fixed and the filename is generated here.
    with path.open("rb") as f:
        conn = http.client.HTTPSConnection("uploads.github.com", timeout=300)
        try:
            conn.request("POST", f"/{API}/{release_id}/assets?name={path.name}", body=f, headers={
                "Authorization": "Bearer " + os.environ["GH_TOKEN"],
                "User-Agent": "DeadQuiet-Windows-Release",
                "Content-Type": "application/zip", "Content-Length": str(path.stat().st_size)
            })
            response = conn.getresponse()
            require(response.status == 201, f"Upload failed with HTTP {response.status}")
            return json.load(response)
        finally:
            conn.close()


def main():
    require(os.environ.get("GITHUB_REPOSITORY") == REPO and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "Manual run on main required")
    receipt = json.loads(os.environ["RECEIPT"])
    require(set(receipt) == {"tag", "base", "patch", "manifest"} and
            all(re.fullmatch("[0-9a-f]{64}", receipt[k]) for k in ("base", "patch", "manifest")), "Bad build receipt")
    tag = receipt["tag"]
    latest = get("/latest")
    previous, target = re.fullmatch(TAG, latest["tag_name"]), re.fullmatch(TAG, tag)
    require(previous and target and tuple(map(int, previous[1].split("."))) <
            tuple(map(int, target[1].split("."))), "Invalid version order")
    old, new = previous[1], target[1]
    base = f"DeadQuiet-{old}-Windows-x64-{previous[2]}.zip"
    patch = f"DeadQuiet-Update-{old}-to-{new}-Windows-x64.zip"
    full = f"DeadQuiet-{new}-Windows-x64-{target[2]}.zip"
    base_id = asset(latest, base, receipt["base"])
    drafts = [item for item in get("?per_page=100") if item["draft"] and item["tag_name"] == tag]
    require(len(drafts) == 1, "Save one draft with the requested tag first")
    draft = drafts[0]
    release_id = int(draft["id"])
    patch_id = asset(draft, patch, receipt["patch"]) if draft["assets"] else None
    require(all(a["name"] in {patch, full} for a in draft["assets"]), "Unrecognized draft files")
    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        output = folder / full
        print("Assembling", tag, "from", latest["tag_name"], flush=True)
        if patch_id:
            download(patch_id, folder / patch)
        else:
            # Optional relay for web-only maintainers. No credentials sent to the website.
            url = "https://nukegamestudio.com/games/dead-quiet/patch-" + receipt["patch"] + ".zip"
            subprocess.run(["curl", "-q", "--fail", "--silent", "--show-error", "--max-time", "240",
                            "--retry", "2", "--max-filesize", "2147483648", "--output", str(folder / patch), url],
                           env={"PATH": os.environ["PATH"]}, check=True)
        with (folder / patch).open("rb") as f:
            require(hashlib.file_digest(f, "sha256").hexdigest() == receipt["patch"], "Patch mismatch")
        download(base_id, folder / base)
        subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("assemble.py")),
                        "--base", str(folder / base), "--patch", str(folder / patch),
                        "--output", str(output), "--base-sha256", receipt["base"],
                        "--patch-sha256", receipt["patch"], "--manifest-sha256", receipt["manifest"],
                        "--from-version", old, "--to-version", new],
                       env={"PATH": os.environ["PATH"], "LANG": "C.UTF-8"}, check=True)
        require(output.stat().st_size <= 2147483648, "File too large for a single asset")
        with output.open("rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        require(get("/latest")["id"] == latest["id"], "Base release changed during assembly")
        fresh = get("/" + str(release_id))
        require(fresh["draft"] and fresh["tag_name"] == tag and fresh["updated_at"] == draft["updated_at"]
                and [(a["id"], a["name"], a["digest"]) for a in fresh["assets"]] ==
                    [(a["id"], a["name"], a["digest"]) for a in draft["assets"]], "Draft changed during assembly")
        if not patch_id:
            upload(release_id, folder / patch)
            fresh = get("/" + str(release_id))
            require(fresh["draft"] and fresh["tag_name"] == tag and
                    asset(fresh, patch, receipt["patch"]), "Draft patch upload failed")
        if not any(a["name"] == full for a in fresh["assets"]):
            upload(release_id, output)
        final = get("/" + str(release_id))
        require(final["draft"] and final["tag_name"] == tag and len(final["assets"]) == 2, "Unexpected final state")
        asset(final, full, sha)
        asset(final, patch, receipt["patch"])
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"## {tag} 已校验，仍是草稿\n\n")
            for name in (full, patch):
                item = next(a for a in final["assets"] if a["name"] == name)
                summary.write(f"- {name} · {item['size']} bytes · {item['digest']}\n")
        print("Verified both assets on the draft. Review before publishing.")


if __name__ == "__main__":
    main()
