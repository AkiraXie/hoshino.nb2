"""对 weibo/x 归档中的媒体文件做内容去重（硬链接），并统计可回收空间。

用途：转发链 a->b->c 与 b->d 会把同一份原图/原视频重复拷进每个转发的 post 目录。
本脚本以文件内容（sha256）为键，把重复文件替换为指向同一 inode 的硬链接，
因此每个 post 目录的 ``images/N.jpg`` 仍然存在、路径与内容不变，文本元数据也不动。

只处理 ``data/weibomsgs`` 与 ``data/x``；不改 message.json，不动数据库。
运行时机：停止 bot 后运行，避免归档写入与替换并发。

    uv run python scripts/dedupe_media.py --report          # 只统计，不修改
    uv run python scripts/dedupe_media.py --apply           # 执行硬链接去重
    uv run python scripts/dedupe_media.py --apply --root data/weibomsgs
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

MEDIA_SUFFIXES = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".mp4", ".mov", ".m4v", ".webm"}
)
DEFAULT_ROOTS = ("data/weibomsgs", "data/x")
CHUNK = 1024 * 1024


@dataclass
class Stats:
    files: int = 0
    bytes: int = 0
    size_groups: int = 0
    candidate_files: int = 0
    candidate_bytes: int = 0
    redundant_copies: int = 0
    duplicate_bytes: int = 0
    hardlink_names: int = 0
    linked: int = 0
    errors: list[str] = field(default_factory=list)


def _iter_media(root: Path) -> list[tuple[Path, int]]:
    found: list[tuple[Path, int]] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if Path(name).suffix.lower() not in MEDIA_SUFFIXES:
                continue
            path = Path(dirpath) / name
            try:
                found.append((path, path.stat().st_size))
            except OSError:
                continue
    return found


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_groups(groups: dict[int, list[Path]]) -> dict[str, list[Path]]:
    hashed: dict[str, list[Path]] = defaultdict(list)
    tasks: list[Path] = [path for paths in groups.values() for path in paths]
    with ThreadPoolExecutor(max_workers=max(4, (os.cpu_count() or 8))) as pool:
        for path, digest in zip(tasks, pool.map(_sha256, tasks), strict=True):
            hashed[digest].append(path)
    return hashed


def _report(root: Path, apply: bool) -> Stats:
    stats = Stats()
    files = _iter_media(root)
    stats.files = len(files)
    stats.bytes = sum(size for _path, size in files)

    by_size: dict[int, list[Path]] = defaultdict(list)
    for path, size in files:
        by_size[size].append(path)
    stats.size_groups = sum(1 for paths in by_size.values() if len(paths) > 1)
    stats.candidate_files = sum(len(paths) for paths in by_size.values() if len(paths) > 1)
    stats.candidate_bytes = sum(
        size * len(paths) for size, paths in by_size.items() if len(paths) > 1
    )

    duplicates = {size: paths for size, paths in by_size.items() if len(paths) > 1 and size > 0}
    print(
        f"[scan] {root}: files={stats.files} bytes={stats.bytes / 2**30:.1f}GiB "
        f"size-groups={stats.size_groups} candidate-files={stats.candidate_files} "
        f"candidate={stats.candidate_bytes / 2**30:.1f}GiB",
        flush=True,
    )
    if not duplicates:
        return stats

    started = time.monotonic()
    hashed = _hash_groups(duplicates)
    print(
        f"[hash] {root}: read {stats.candidate_bytes / 2**30:.1f}GiB in "
        f"{time.monotonic() - started:.1f}s",
        flush=True,
    )

    for paths in hashed.values():
        if len(paths) < 2:
            continue
        keep = paths[0]
        try:
            keep_size = keep.stat().st_size
            inodes = {(path.stat().st_dev, path.stat().st_ino) for path in paths}
        except OSError as exc:
            stats.errors.append(f"{keep}: {exc}")
            continue
        # 已经硬链接在一起的文件占同一份磁盘空间，不算浪费。
        stats.redundant_copies += max(0, len(inodes) - 1)
        stats.hardlink_names += len(paths) - len(inodes)
        stats.duplicate_bytes += keep_size * (len(inodes) - 1)
        if not apply:
            continue
        for path in paths:
            try:
                if _relink(keep, path):
                    stats.linked += 1
            except OSError as exc:
                stats.errors.append(f"{path}: {exc}")

    print(
        f"[{'apply' if apply else 'report'}] {root}: redundant-copies={stats.redundant_copies} "
        f"hardlink-names={stats.hardlink_names} "
        f"reclaimable={stats.duplicate_bytes / 2**30:.1f}GiB linked={stats.linked} "
        f"errors={len(stats.errors)}",
        flush=True,
    )
    return stats


def _relink(keep: Path, path: Path) -> bool:
    """把 ``path`` 换成指向 ``keep`` 的硬链接（同一 inode，保留所有路径）。

    返回是否真的替换了（已经是同一 inode 时返回 False）。
    """
    keep_stat = keep.stat()
    path_stat = path.stat()
    if (keep_stat.st_dev, keep_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino):
        return False
    temporary = path.with_name(f".{path.name}.dedupe")
    temporary.unlink(missing_ok=True)
    os.link(keep, temporary)
    os.replace(temporary, path)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", dest="roots", action="append", help="归档根目录，可重复")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="执行硬链接去重（默认只统计）")
    mode.add_argument("--report", action="store_true", help="只统计，不修改（默认）")
    parser.set_defaults(apply=False)
    args = parser.parse_args(argv)

    roots = [Path(root) for root in (args.roots or DEFAULT_ROOTS)]
    total = Stats()
    for root in roots:
        if not root.is_dir():
            print(f"[skip] {root}: not a directory", file=sys.stderr)
            continue
        stats = _report(root, args.apply)
        total.files += stats.files
        total.bytes += stats.bytes
        total.redundant_copies += stats.redundant_copies
        total.duplicate_bytes += stats.duplicate_bytes
        total.hardlink_names += stats.hardlink_names
        total.linked += stats.linked
        total.errors.extend(stats.errors)

    print(
        f"[total] files={total.files} archive={total.bytes / 2**30:.1f}GiB "
        f"redundant-copies={total.redundant_copies} "
        f"hardlink-names={total.hardlink_names} "
        f"reclaimable={total.duplicate_bytes / 2**30:.1f}GiB linked={total.linked} "
        f"errors={len(total.errors)}"
    )
    for error in total.errors[:20]:
        print(f"  error: {error}", file=sys.stderr)
    return 1 if total.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
