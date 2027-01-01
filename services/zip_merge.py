"""Merge ZIP entries in order without extracting them onto the filesystem."""
import io
import re
import stat
import unicodedata
import zipfile
from pathlib import PurePosixPath


MAX_ENTRIES = 30_000
CHUNK_SIZE = 256 * 1024
WINDOWS_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)


def _entry_parts(info):
    name = info.orig_filename.replace("\\", "/")
    directory = name.endswith("/")
    parts = tuple(name.removesuffix("/").split("/"))
    if len(parts) > 32 or len(name.encode("utf-8")) > 1024 or any(
        not part or part in (".", "..") or part.endswith((".", " ")) or WINDOWS_RESERVED.match(part)
        or len(part.encode("utf-8")) > 255 or re.search(r'[\x00-\x1f\x7f<>:"|?*]', part)
        for part in parts
    ):
        raise ValueError("压缩包内有不安全的文件路径或文件名，请修改后重试。")
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG) or info.flag_bits & 1:
        raise ValueError("只支持普通文件和文件夹，请移除链接、特殊文件或加密条目。")
    return parts, directory


class BoundedOutput(io.BufferedRandom):
    def __init__(self, path, limit):
        super().__init__(io.FileIO(path, "x+"))
        self.limit = limit

    def write(self, data):
        if self.tell() + len(data) > self.limit:
            raise ValueError("合并后的 ZIP 超过发送上限，请减少本次上传的文件。")
        return super().write(data)


class ZipMerger:
    def __init__(self, output, max_expanded):
        self.output = output
        self.max_expanded = max_expanded
        self.entries = 0
        self.expanded = 0
        self.files = 0
        self.renamed = 0
        self._names = {}
        self._next_suffix = {}
        self._written_dirs = set()

    @staticmethod
    def _key(parts):
        return tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)

    def _claim(self, parent, name, directory):
        key = self._key((*parent, name))
        existing = self._names.get(key)
        if existing is None:
            self._names[key] = name, directory
            return name
        if directory and existing[1]:
            return existing[0]
        extension = "" if directory else PurePosixPath(name).suffix
        if len(extension.encode("utf-8")) > 127:
            extension = ""
        stem = name.removesuffix(extension) if extension else name
        collision = key, directory
        for index in range(self._next_suffix.get(collision, 2), MAX_ENTRIES + 2):
            suffix = f"_{index}{extension}"
            usable = 255 - len(suffix.encode("utf-8"))
            alternative = stem.encode("utf-8")[:usable].decode("utf-8", errors="ignore") + suffix
            key = self._key((*parent, alternative))
            if key not in self._names:
                self._names[key] = alternative, directory
                self._next_suffix[collision] = index + 1
                return alternative
        raise ValueError("压缩包中的重名条目太多，请先重命名。")

    def append(self, source, cancelled=lambda: False):
        with zipfile.ZipFile(source) as incoming:
            infos = incoming.infolist()
            self.entries += len(infos)
            self.expanded += sum(info.file_size for info in infos)
            if self.entries > MAX_ENTRIES or self.expanded > self.max_expanded:
                raise ValueError("合计条目数或解压大小超过上限，请减少本次上传的文件。")
            directories = {(): ()}
            for info in infos:
                if cancelled():
                    raise ValueError("本次 ZIP 合并已取消。")
                parts, is_directory = _entry_parts(info)
                parents = parts if is_directory else parts[:-1]
                for depth, component in enumerate(parents, 1):
                    prefix = parents[:depth]
                    if prefix not in directories:
                        target_parent = directories[prefix[:-1]]
                        directories[prefix] = (*target_parent, self._claim(target_parent, component, True))
                parent = directories[parents]
                if is_directory:
                    name = "/".join(parent) + "/"
                    if name not in self._written_dirs:
                        self.output.writestr(name, b"")
                        self._written_dirs.add(name)
                    continue

                target = (*parent, self._claim(parent, parts[-1], False))
                if target != parts:
                    self.renamed += 1
                with incoming.open(info) as reader, self.output.open(
                    "/".join(target), "w", force_zip64=info.file_size >= zipfile.ZIP64_LIMIT // 2,
                ) as writer:
                    while chunk := reader.read(CHUNK_SIZE):
                        if cancelled():
                            raise ValueError("本次 ZIP 合并已取消。")
                        writer.write(chunk)
                self.files += 1
