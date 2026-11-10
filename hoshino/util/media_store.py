"""按源 URL 去重的媒体存量存储（weibo / x 转发链共用）。

转发链 a->b->c 与 b->d 会把同一份原图/原视频带进多个 post 目录。这里以源 URL
的 sha256 作为 blob 名：同一 URL 只保留一个物理文件，各 post 目录用硬链接引用
同一 inode。post 的文本与 ``message.json`` 仍然各存各的（见 AGENTS.md 的归档约定）。

设计约束：

- 只做硬链接/原样拷贝，绝不在已有文件上原地写入：归档里的媒体文件可能被多个
  post 共享，截断写会连带破坏其它 post。替换一律走同目录临时文件 + ``os.replace``。
- 跨文件系统时硬链接失败，退化为复制（``copy2``），语义仍是"目标文件内容正确"。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
from pathlib import Path

from hoshino import data_dir


class MediaBlobStore:
    """同一源 URL 只存一份的媒体存量。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or (data_dir / "media_blobs")

    def path_for(self, url: str) -> Path:
        """返回 URL 对应的 blob 路径（不保证已存在）。"""
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.root / digest[:2] / digest

    async def lookup(self, url: str) -> Path | None:
        """返回该 URL 已存的 blob；从未下载过则为 None。"""
        path = self.path_for(url)
        return path if await asyncio.to_thread(path.exists) else None

    async def adopt(self, url: str, source: Path) -> Path:
        """把已下载的 ``source`` 纳入存量，返回 blob 路径。

        ``source`` 本身保持可用（与 blob 同一 inode）；blob 已存在时直接复用。
        """
        return await asyncio.to_thread(self._adopt_sync, url, source)

    async def link(self, source: Path, target: Path) -> Path:
        """让 ``target`` 指向 ``source`` 的同一 inode，原子替换旧文件。"""
        return await asyncio.to_thread(self._link_sync, source, target)

    def _adopt_sync(self, url: str, source: Path) -> Path:
        blob = self.path_for(url)
        if blob.exists():
            return blob
        blob.parent.mkdir(parents=True, exist_ok=True)
        temporary = blob.with_name(f".{blob.name}.part")
        temporary.unlink(missing_ok=True)
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copy2(source, temporary)
        os.replace(temporary, blob)
        return blob

    def _link_sync(self, source: Path, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            try:
                if os.path.samefile(source, target):
                    return target
            except OSError:
                pass
        temporary = target.with_name(f".{target.name}.link")
        temporary.unlink(missing_ok=True)
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copy2(source, temporary)
        os.replace(temporary, target)
        return target


media_blobs = MediaBlobStore()

__all__ = ["MediaBlobStore", "media_blobs"]
