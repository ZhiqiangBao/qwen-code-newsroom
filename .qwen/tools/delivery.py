"""Deliver a signed edition to the existing Windows shortcut and the project's Pages site."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import publish

SITE = "https://zhiqiangbao.github.io/qwen-code-newsroom/"
PROJECT = "zhiqiangbao/qwen-code-newsroom"
DATED_PAGE = re.compile(r"\d{4}-\d{2}-\d{2}\.html")


def _git(root: Path, *args: str, data: bytes | None = None, index: Path | None = None) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], input=data, capture_output=True,
                              env=env, timeout=35, check=False)
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"Git {args[0]} 超时") from exc
    if proc.returncode:
        raise OSError(f"Git {args[0]} 未完成，退出码 {proc.returncode}")
    return proc.stdout


def _remote_head(root: Path) -> str:
    remote = _git(root, "remote", "get-url", "origin").decode().strip().lower().removesuffix(".git")
    if remote not in (f"https://github.com/{PROJECT}", f"git@github.com:{PROJECT}", f"ssh://git@github.com/{PROJECT}"):
        raise ValueError("运行库的 origin 与本报的发布仓库不一致")
    _git(root, "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main")
    return _git(root, "rev-parse", "refs/remotes/origin/main").decode().strip()


def _tree(root: Path, revision: str, *paths: str) -> dict[str, str]:
    records = _git(root, "ls-tree", "-r", "-z", revision, "--", *paths).split(b"\0")
    found = {}
    for record in filter(None, records):
        attr, raw_name = record.split(b"\t", 1)
        mode, kind, oid = attr.split()
        if kind == b"blob" and mode == b"100644":
            found[raw_name.decode("utf-8")] = oid.decode()
    return found


def _latest(root: Path, revision: str, stamp: str) -> str:
    names = _git(root, "ls-tree", "--name-only", revision + ":docs").decode().splitlines()
    return max([stamp, *(name[:-5] for name in names if DATED_PAGE.fullmatch(name))])


def _publish_git(root: Path, stamp: str, bundle: dict[str, bytes]) -> tuple[str, str]:
    archive = "docs/" + stamp + ".html"
    base = _remote_head(root)
    blobs = {"docs/" + name: _git(root, "hash-object", "-w", "--stdin", data=data).decode().strip()
             for name, data in bundle.items()}
    for attempt in range(2):
        latest = _latest(root, base, stamp)
        blobs["docs/index.html"] = (blobs[archive] if latest == stamp
                                    else _git(root, "rev-parse", base + ":docs/" + latest + ".html").decode().strip())
        if _tree(root, base, *blobs) == blobs:
            return base, latest
        with tempfile.TemporaryDirectory(prefix="weekly-pages-index-") as temp:
            index = Path(temp) / "index"
            _git(root, "read-tree", base, index=index)
            records = b"".join(f"100644 {oid}\t{name}\0".encode() for name, oid in blobs.items())
            _git(root, "update-index", "-z", "--index-info", data=records, index=index)
            tree = _git(root, "write-tree", index=index).decode().strip()
        commit = _git(root, "commit-tree", tree, "-p", base, "-m", f"发行 {stamp} 星期时报").decode().strip()
        try:
            _git(root, "push", "origin", commit + ":refs/heads/main")
        except OSError:
            updated = _remote_head(root)
            if attempt or updated == base:
                raise
            base = updated
            continue
        base = _remote_head(root)
        if _tree(root, base, *blobs) == blobs:
            return base, latest
    raise OSError("远端更新期间首页或归档发生变化，需要重新核对")


def _desktop_dir() -> Path:
    script = r"""
$ErrorActionPreference='Stop'
$desk=[Environment]::GetFolderPath('DesktopDirectory')
$lnk=Join-Path $desk '星期时报.lnk'
if(!(Test-Path -LiteralPath $lnk -PathType Leaf)){throw 'missing shortcut'}
$link=(New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
if([IO.Path]::GetFileName($link.TargetPath) -ine 'wscript.exe'){throw 'unexpected shortcut target'}
$script=$link.Arguments.Trim().Trim('"')
if([IO.Path]::GetFileName($script) -ne '打开最新.vbs' -or !(Test-Path -LiteralPath $script -PathType Leaf)){throw 'unknown desktop edition launcher'}
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::Write([IO.Path]::GetDirectoryName((Resolve-Path -LiteralPath $script).Path))
"""
    try:
        p = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, timeout=15, check=False)
    except subprocess.TimeoutExpired as exc:
        raise OSError("读取桌面入口超时") from exc
    if p.returncode or not p.stdout.strip():
        raise OSError("无法定位星期时报桌面快捷方式的阅读目录")
    return Path(p.stdout.decode("utf-8-sig")).resolve(strict=True)


def _desktop_write(folder: Path, archive: str, bundle: dict[str, bytes]) -> None:
    # The reader sees the dated HTML only after every referenced asset is present.
    for name in [*(p for p in bundle if p != archive), archive]:
        dest = (folder / name).resolve()
        if not dest.is_relative_to(folder):
            raise ValueError("发布文件超出桌面阅读目录")
        if not dest.is_file() or dest.read_bytes() != bundle[name]:
            publish._atomic_write(dest, bundle[name])
        if dest.read_bytes() != bundle[name]:
            raise OSError("桌面文件回读与候选不符：" + name)


def _verify_web(revision: str, expected: dict[str, bytes]) -> None:
    pending = dict(expected)
    deadline = time.monotonic() + 110
    while pending:
        for name in list(pending):
            remaining = deadline - time.monotonic()
            if remaining < 1:
                raise OSError("GitHub Pages 尚未返回已发布的版本：" + next(iter(pending)))
            request = urllib.request.Request(SITE + name + "?v=" + revision,
                                             headers={"Cache-Control": "no-cache", "User-Agent": "MondayTimes-Delivery"})
            try:
                with urllib.request.urlopen(request, timeout=min(10, remaining)) as reply:
                    if reply.read(len(pending[name]) + 1) == pending[name]:
                        del pending[name]
            except (OSError, TimeoutError):
                pass
        if pending:
            time.sleep(min(5, max(0, deadline - time.monotonic())))


def deliver(root: Path, stamp: str, fingerprint: str | None = None) -> dict:
    root = root.resolve()
    checked = publish.final_status(root, stamp)
    if not checked.get('ok'):
        raise ValueError(checked.get('error') or '缺少同版终审')
    if fingerprint is None:
        fingerprint = checked["fingerprint"]
    verified, files, _, _ = publish._reviewed_candidate(
        root, stamp, check_inputs=True, legacy=checked.get("legacy_published") is True)
    if fingerprint != verified:
        raise ValueError("交付指纹与当前校样不符")
    archive = stamp + ".html"
    bundle = {name if name != "index.html" else archive: data for name, data in files.items()}
    # One destination can complete while the other is unavailable. Replays use the same signed bytes.
    problems = []
    desktop = None
    try:
        desktop = _desktop_dir()
        _desktop_write(desktop, archive, bundle)
    except (ValueError, OSError) as exc:
        problems.append(str(exc))
    try:
        revision, latest = _publish_git(root, stamp, bundle)
        front = bundle[archive] if latest == stamp else _git(root, "show", f"{revision}:docs/{latest}.html")
        expected = {**bundle, "index.html": front}
        if latest != stamp and desktop is not None:
            # Reconcile an older desktop after a delayed back issue without rolling the homepage back.
            latest_archive = latest + ".html"
            members = _tree(root, revision, "docs/assets/" + latest + "/")
            current = {path.removeprefix("docs/"): _git(root, "cat-file", "blob", oid) for path, oid in members.items()}
            current[latest_archive] = front
            _desktop_write(desktop, latest_archive, current)
            expected.update(current)
        _verify_web(revision, expected)
    except (ValueError, OSError) as exc:
        problems.append(str(exc))
    if problems:
        raise OSError("；".join(problems))
    # Match the existing VBS shortcut's filename filter and lexical ordering.
    opened = max((p for p in desktop.glob("*.html") if len(p.stem) == 10 and p.stem[4] == p.stem[7] == "-"),
                 key=lambda p: p.name.lower())
    if opened.name != latest + ".html" or opened.read_bytes() != front:
        raise OSError("桌面快捷方式选中的最新归档与线上首页不一致")
    return {"outcome": "delivered", "fingerprint": verified, "commit": revision,
            "github": SITE + archive, "github_home": SITE, "desktop": str(desktop / archive),
            "desktop_latest": str(opened), "latest_edition": latest}


def main() -> int:
    parser = argparse.ArgumentParser(description="Deliver the signed candidate for one edition.")
    parser.add_argument("--date", required=True)
    args = parser.parse_args()
    import edition

    try:
        stamp = edition.issue_date(args.date).isoformat()
        result = deliver(Path(__file__).resolve().parents[2], stamp)
    except (OSError, ValueError) as exc:
        print(json.dumps({"outcome": "not_delivered", "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
