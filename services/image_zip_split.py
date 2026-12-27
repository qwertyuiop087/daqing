"""Split a ZIP at an image, using the entry order stored in the archive."""
import re
import shutil
import stat
import zipfile
from collections import Counter
from pathlib import PurePosixPath

from services.phone_subtract import detect_text_encoding


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
                  ".heic", ".heif", ".avif", ".jfif"}
MAX_ENTRIES = 10_000
MAX_OUTPUT_BYTES = 48 * 1024 * 1024
_PHONE = re.compile(r"(?<![0-9])(?:(?:\+|00)?86)?(?P<cn>1[3-9][0-9]{9})(?![0-9])"
                    r"|(?<![0-9])(?:\+|00)(?P<intl>[1-9][0-9]{6,14})(?![0-9])")
_NAME_DELIMITERS = " \t_+-—·,，;；:：|/()（）[]【】"
_IMAGE_SERIAL = re.compile(r"^\s*[0-9]{1,6}(?:[ \t_+\-—·]+|[.、][ \t]*)")


def image_display_name(filename):
    """Remove a short serial prefix from the basename, keeping its directory."""
    path = PurePosixPath(filename)
    clean_stem = _IMAGE_SERIAL.sub("", path.stem, count=1)
    if not clean_stem.strip(_NAME_DELIMITERS + ".") or clean_stem == path.stem:
        return filename
    return str(path.with_name(clean_stem + path.suffix))


def phone_numbers(text):
    for match in _PHONE.finditer(text):
        yield match["cn"] or match["intl"]


def image_contact(filename):
    stem = PurePosixPath(image_display_name(filename)).stem
    matches = list(_PHONE.finditer(stem))
    if len(matches) != 1:
        return None
    match = matches[0]
    name = " ".join(part.strip(_NAME_DELIMITERS) for part in (stem[:match.start()], stem[match.end():])
                    if part.strip(_NAME_DELIMITERS))
    if not name:
        return None
    return name, match["cn"] or match["intl"]


def contacts_text(names, phone_first):
    rows = []
    skipped = 0
    for filename in names:
        contact = image_contact(filename)
        if contact is None:
            skipped += 1
            continue
        name, phone = contact
        rows.append(f"{phone}\t{name}\n" if phone_first else f"{name}\t{phone}\n")
    return "".join(rows).encode("utf-8"), len(rows), skipped


def write_paired_txt(source, output_plans, names, position):
    """Cut a paired text file at the first line with the selected image's phone."""
    encoding = detect_text_encoding(source)
    counts = []
    image_phones = list(phone_numbers(PurePosixPath(names[position - 1]).stem))
    if len(image_phones) != 1:
        raise ValueError("切点图片的文件名没有唯一手机号，无法同步切 TXT。")
    cut_phone = image_phones[0]
    with open(source, encoding=encoding, newline="") as src:
        cut_row = next((i for i, line in enumerate(src, 1) if cut_phone in phone_numbers(line)), None)
    if cut_row is None:
        raise ValueError("对应 TXT 中找不到切点手机号。请更换 TXT 或切点。")

    for output, start, _ in output_plans:
        count = 0
        with open(source, encoding=encoding, newline="") as src, open(output, "w", encoding="utf-8", newline="") as dst:
            for index, line in enumerate(src, 1):
                keep = index <= cut_row if start == 0 else index > cut_row
                if keep:
                    dst.write(line)
                    count += 1
        counts.append(count)
    return counts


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
    def exact_match(name):
        for spelling in (name, image_display_name(name)):
            path = PurePosixPath(spelling)
            if folded in (spelling.casefold(), path.name.casefold(), path.stem.casefold()):
                return True
        return False

    exact = [index for index, name in enumerate(names, 1) if exact_match(name)]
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
            segment = images[start:stop]
            clean_names = [image_display_name(name) for name, _ in segment]
            counts = Counter(name.casefold() for name in clean_names)
            originals = {name.casefold() for name, _ in segment}
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as packed:
                for (name, info), clean in zip(segment, clean_names):
                    # Preserve the original name if stripping would make two entries collide.
                    key = clean.casefold()
                    target = clean if counts[key] == 1 and key not in originals else name
                    with archive.open(info) as src, packed.open(target, "w") as dst:
                        shutil.copyfileobj(src, dst, length=256 * 1024)
            if output.stat().st_size > max_output:
                raise ValueError("生成的 ZIP 超过发送大小限制。")
