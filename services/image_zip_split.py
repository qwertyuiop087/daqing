"""Split a ZIP at an image, using the entry order stored in the archive."""
import os
import re
import shutil
import stat
import subprocess
import zipfile
from pathlib import Path, PurePosixPath

from services.phone_subtract import detect_text_encoding


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
                  ".heic", ".heif", ".avif", ".jfif"}
MAX_ENTRIES = 10_000
MAX_OUTPUT_BYTES = 48 * 1024 * 1024
MAX_BATCH_PARTS = 100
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


def write_paired_txt(source, output_plans, names):
    """Write TXT rows in image order, omitting any leading serial."""
    image_phones = []
    seen = set()
    for index, name in enumerate(names, 1):
        phones = set(phone_numbers(PurePosixPath(image_display_name(name)).stem))
        if len(phones) != 1:
            raise ValueError(f"ZIP 第 {index:,} 张图片的文件名需要有一个可识别的手机号。")
        phone = phones.pop()
        if phone in seen:
            raise ValueError(f"ZIP 第 {index:,} 张图片的手机号与前面的图片重复，无法一一对应 TXT。")
        seen.add(phone)
        image_phones.append(phone)

    encoding = detect_text_encoding(source)
    lines_by_phone = {}
    unmatched = 0
    with open(source, encoding=encoding, newline="") as src:
        for index, line in enumerate(src, 1):
            if not line.strip():
                continue
            line = _IMAGE_SERIAL.sub("", line, count=1)
            phones = set(phone_numbers(line))
            if len(phones) != 1:
                raise ValueError(f"TXT 第 {index:,} 行需要有一个可识别的手机号。")
            phone = phones.pop()
            if phone not in seen:
                unmatched += 1
                continue
            if phone in lines_by_phone:
                raise ValueError(f"TXT 第 {index:,} 行的手机号与前面重复，无法一一对应图片。")
            lines_by_phone[phone] = line

    missing = len(image_phones) - len(lines_by_phone)
    if missing or unmatched:
        raise ValueError(f"ZIP 和 TXT 的手机号无法一一对应。{missing:,} 张图片缺少对应行，"
                         f"{unmatched:,} 行 TXT 找不到对应图片。请检查后更换对应 TXT。")

    for output, start, stop in output_plans:
        with open(output, "w", encoding="utf-8", newline="") as dst:
            for index in range(start, stop):
                line = lines_by_phone[image_phones[index]]
                dst.write(line)
                if index + 1 < stop and not line.endswith(("\r", "\n")):
                    dst.write("\n")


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


def _rar_converter():
    explicit = os.getenv("IMAGE_RAR_TOOL", "").strip()
    if explicit:
        return explicit
    found = shutil.which("bsdtar")
    if found:
        return found
    if os.name == "nt":
        found = shutil.which("tar")  # Windows 自带的 bsdtar
        if found:
            return found
    raise ValueError("服务器未安装 RAR 解压组件（libarchive-tools），请联系管理员。")


def rar_to_zip(source, output):
    """Convert RAR to ZIP while keeping the archive entry order and names."""
    source, output = Path(source), Path(output)
    temporary = output.with_name(output.name + ".tmp.zip")
    temporary.unlink(missing_ok=True)
    tool = _rar_converter()
    try:
        result = subprocess.run(
            [tool, "-a", "-cf", str(temporary), "@" + str(source)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=3600, check=False,
        )
    except subprocess.TimeoutExpired:
        temporary.unlink(missing_ok=True)
        raise ValueError("RAR 解压超时，请缩小压缩包后重试。") from None
    except OSError:
        temporary.unlink(missing_ok=True)
        raise ValueError("服务器无法运行 RAR 解压组件，请联系管理员。") from None
    if result.returncode != 0 or not temporary.is_file():
        temporary.unlink(missing_ok=True)
        raise ValueError("RAR 读取失败，请确认压缩包未加密、未损坏，且是完整 RAR。")
    try:
        with zipfile.ZipFile(temporary):
            pass
    except zipfile.BadZipFile:
        temporary.unlink(missing_ok=True)
        raise ValueError("RAR 转换失败，请重试。") from None
    temporary.replace(output)
    return output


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


def plan_batches(archive, max_expanded, max_output, *, count=None, size=None):
    """Plan bounded ZIPs in entry order, without reading image data."""
    if (count is None) == (size is None) or (count is not None and count < 1):
        raise ValueError("请选择每包图片张数或大小。")
    limit = min(size, max_output) if size is not None else max_output
    images = _images(archive, max_expanded)
    ranges = []
    start = 0
    end_record = zipfile.sizeEndCentDir
    current_size = end_record
    for index, (name, info) in enumerate(images):
        # Stored entries in a seekable ZIP have fixed headers and no data descriptor.
        entry_size = info.file_size + zipfile.sizeFileHeader + zipfile.sizeCentralDir + 2 * len(name.encode("utf-8"))
        if entry_size + end_record > limit:
            raise ValueError(f"第 {index + 1:,} 张图片单独打包也超过上限，请调大分包大小或移除这张图片。")
        if index > start and (current_size + entry_size > limit or index - start == count):
            ranges.append((start, index))
            start = index
            current_size = end_record
        current_size += entry_size
    ranges.append((start, len(images)))
    if len(ranges) > MAX_BATCH_PARTS:
        raise ValueError(f"此次会生成 {len(ranges):,} 包，一次最多发 {MAX_BATCH_PARTS} 包。请调大每包张数或大小。")
    return images, ranges


def write_image_archive(archive, images, output, max_output, *, stored=False):
    """Write a standalone ZIP of images through a bounded copy buffer."""
    compression = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(output, "w", compression=compression, compresslevel=1) as packed:
        for name, info in images:
            with archive.open(info) as src, packed.open(name, "w") as dst:
                shutil.copyfileobj(src, dst, length=256 * 1024)
    if output.stat().st_size > max_output:
        raise ValueError("生成的 ZIP 超过发送大小限制。")


def write_segments(source, plans, max_expanded, max_output=MAX_OUTPUT_BYTES):
    """Copy images through bounded buffers, without unpacking onto the filesystem."""
    with zipfile.ZipFile(source) as archive:
        images = _images(archive, max_expanded)
        for output, start, stop in plans:
            if not 0 <= start < stop <= len(images):
                raise ValueError("切点无效，请重新选择图片。")
            write_image_archive(archive, images[start:stop], output, max_output)
