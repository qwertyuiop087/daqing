"""Keep source lines unless they contain a phone token from a second file."""
import codecs
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory


_TOKEN = re.compile(r"(?<![0-9])\+?[0-9]{7,17}(?![0-9])")


def _phones(line):
    for match in _TOKEN.finditer(line):
        number = match.group()
        if number.startswith("+"):
            number = number[1:]
        elif number.startswith("00") and len(number) >= 9:
            number = number[2:]
        if len(number) == 13 and number.startswith("861") and number[3] in "3456789":
            number = number[2:]
        if 7 <= len(number) <= 15:
            yield number


def detect_text_encoding(path):
    with open(path, "rb") as source:
        head = source.read(4)
        if head.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            return "utf-32"
        if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return "utf-16"
        if head.startswith(codecs.BOM_UTF8):
            return "utf-8-sig"
        for encoding in ("utf-8", "gb18030", "big5"):
            source.seek(0)
            decoder = codecs.getincrementaldecoder(encoding)()
            try:
                while chunk := source.read(1024 * 1024):
                    decoder.decode(chunk)
                decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                continue
            return encoding
    raise ValueError("无法识别文本编码，请保存为 UTF-8 后重试。")


@dataclass(frozen=True)
class Result:
    source_rows: int
    removed: int
    exclusions: int

    @property
    def kept(self):
        return self.source_rows - self.removed


@dataclass(frozen=True)
class Progress:
    stage: str
    files: int
    current_file: int = 0
    file_rows: int = 0
    counted: int = 0
    source_total: int | None = None
    scanned: int = 0
    removed: int = 0


def subtract_file(source, exclusions, output, on_progress=None):
    """Use a temporary disk index and preserve the surviving line contents."""
    source_encoding = detect_text_encoding(source)
    if isinstance(exclusions, (str, Path)):
        exclusions = [exclusions]
    files = len(exclusions)

    def report(stage, **counts):
        if on_progress is not None:
            on_progress(Progress(stage, files, **counts))

    output = Path(output)
    source_rows = removed = 0
    with TemporaryDirectory(prefix="index_", dir=output.parent) as temp:
        with closing(sqlite3.connect(Path(temp) / "phones.db")) as db:
            db.execute("CREATE TABLE phones (value TEXT PRIMARY KEY) WITHOUT ROWID")
            for index, path in enumerate(exclusions, start=1):
                report("index", current_file=index)
                file_rows = 0
                with open(path, encoding=detect_text_encoding(path), newline="") as sub:
                    while lines := list(islice(sub, 4096)):
                        db.executemany("INSERT OR IGNORE INTO phones VALUES (?)", ((p,) for line in lines for p in _phones(line)))
                        file_rows += len(lines)
                        report("index", current_file=index, file_rows=file_rows)
            db.commit()
            exclusions_count = db.execute("SELECT count(*) FROM phones").fetchone()[0]
            if not exclusions_count:
                raise ValueError("副文件里没找到号码，请重新发送副文件。")

            source_total = 0
            report("count")
            with open(source, encoding=source_encoding, newline="") as src, output.open("w", encoding="utf-8", newline="") as dst:
                for source_total, _ in enumerate(src, start=1):
                    if source_total % 4096 == 0:
                        report("count", counted=source_total)
                src.seek(0)
                report("scan", source_total=source_total)
                while lines := list(islice(src, 256)):
                    row_phones = [set(_phones(line)) for line in lines]
                    candidates = iter(set().union(*row_phones))
                    found = set()
                    while keys := list(islice(candidates, 500)):
                        placeholders = ",".join("?" for _ in keys)
                        found.update(row[0] for row in db.execute(
                            f"SELECT value FROM phones WHERE value IN ({placeholders})", keys
                        ))
                    for line, phones in zip(lines, row_phones):
                        source_rows += 1
                        if phones & found:
                            removed += 1
                        else:
                            dst.write(line)
                    report("scan", source_total=source_total, scanned=source_rows, removed=removed)
    return Result(source_rows, removed, exclusions_count)
