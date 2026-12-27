"""Split a ZIP at an image, using the entry order stored in the archive."""
import re
import shutil
import stat
import zipfile
from pathlib import PurePosixPath


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
                  ".heic", ".heif", ".avif", ".jfif"}
MAX_ENTRIES = 10_000
MAX_OUTPUT_BYTES = 48 * 1024 * 1024


def _images(archive, max_expanded):
    infos = archive.infolist()
    if len(infos) > MAX_ENTRIES:
        raise ValueError(f"ZIP 内最多支持 {MAX_ENTRIES:,} 个条目。")
    images = []
    seen = set()
    expanded = 0
    for info in infos:
        name = info.filename.replace("\\", "/")
        path = PurePosixPath(name)
        if info.is_dir() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if any(part in ("", ".", "..") for part in name.split("/")) or ":" in name or any(ord(c) < 32 for c in name):
            raise ValueError("ZIP 中有不安全的图片路径，请重新压缩。")
        if stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1:
            raise ValueError("ZIP 中有链接或加密图片，请使用普通 ZIP。")
        key = name.casefold()
        if key in seen:
            raise ValueError("ZIP 中有路径完全相同的图片，请先重命名。")
        seen.add(key)
        expanded += info.file_size
        if expanded > max_expanded:
            raise ValueError(f"图片解压后总大小超过 {max_expanded // 1024**2} MB。")
        images.append((name, info))
    if not images:
        raise ValueError("ZIP 中没有找到支持的图片。")
    return images


def image_names(source, max_expanded):
    with zipfile.ZipFile(source) as archive:
        return [name for name, _ in _images(archive, max_expanded)]


def find_images(names: list[str], query: str) -> list[int]:
    """Return one-based positions. Direct path/filename matches take precedence."""
    query = query.strip().replace("\\", "/")
    if not query:
        return []
    if re.fullmatch(r"[0-9]{1,5}", query):
        index = int(query)
        return [index] if 1 <= index <= len(names) else []
    folded = query.casefold()
    exact = [index for index, name in enumerate(names, 1)
             if folded in (name.casefold(), PurePosixPath(name).name.casefold(), PurePosixPath(name).stem.casefold())]
    if exact:
        return exact
    if re.fullmatch(r"[0-9+]{7,18}", query):
        domestic = re.fullmatch(r"(?:(?:\+|00)?86)?(1[3-9][0-9]{9})", query)
        pattern = r"(?:(?:\+|00)?86)?" + domestic[1] if domestic else re.escape(query)
        token = re.compile(r"(?<![0-9])" + pattern + r"(?![0-9])")
        return [index for index, name in enumerate(names, 1) if token.search(PurePosixPath(name).stem)]
    return [index for index, name in enumerate(names, 1) if folded in PurePosixPath(name).stem.casefold()]


def write_segments(source, plans, max_expanded, max_output=MAX_OUTPUT_BYTES):
    """Copy images through bounded buffers, without unpacking onto the filesystem."""
    with zipfile.ZipFile(source) as archive:
        images = _images(archive, max_expanded)
        for output, start, stop in plans:
            if not 0 <= start < stop <= len(images):
                raise ValueError("切点无效，请重新选择图片。")
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as packed:
                for name, info in images[start:stop]:
                    with archive.open(info) as src, packed.open(name, "w") as dst:
                        shutil.copyfileobj(src, dst, length=256 * 1024)
            if output.stat().st_size > max_output:
                raise ValueError("生成的 ZIP 超过发送大小限制。")
