"""Regression tests for ordering ZIP entries and paired TXT rows."""
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services import image_zip_split as split


class PairedOrderTests(unittest.TestCase):
    def test_split_and_extraction_follow_archive_order_even_with_serials(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, text = root / "source.zip", root / "source.txt"
            with ZipFile(source, "w") as archive:
                for entry in ("003_M_13700000003.png", "001_Z_13800000001.png", "002_A_13900000002.png"):
                    archive.writestr(entry, b"image")
            text.write_bytes(
                "003_第三 13700000003\r\n\r\n13900000002\t第二\r\n001、第一 +8613800000001".encode("gb18030")
            )
            plans = [(root / "front.zip", 0, 2), (root / "back.zip", 2, 3)]
            txt_plans = [(path.with_suffix(".txt"), start, stop) for path, start, stop in plans]
            names = split.image_names(source, 1024)
            self.assertEqual(names, ["003_M_13700000003.png", "001_Z_13800000001.png", "002_A_13900000002.png"])
            self.assertEqual(split.find_images(names, "13800000001"), [2])
            self.assertEqual(split.contacts_text(names, True),
                             (b"13700000003\tM\n13800000001\tZ\n13900000002\tA\n", 3, 0))
            split.write_paired_txt(text, txt_plans, names)
            split.write_segments(source, plans, 1024)

            for (archive_path, _, _), (txt_path, start, stop) in zip(plans, txt_plans):
                with ZipFile(archive_path) as archive:
                    expected = names[start:stop]
                    self.assertEqual(archive.namelist(), expected)
                    phones = [next(split.phone_numbers(name)) for name in archive.namelist()]
                rows = txt_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual([next(split.phone_numbers(row)) for row in rows], phones)
            self.assertEqual(txt_plans[0][0].read_text(encoding="utf-8").splitlines(),
                             ["第三 13700000003", "第一 +8613800000001"])
            self.assertEqual(txt_plans[1][0].read_text(encoding="utf-8").splitlines(),
                             ["13900000002\t第二"])

    def test_incomplete_or_duplicate_serials_keep_archive_order(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.zip"
            for names in (
                ["003_Z.png", "001_A.png", "M.png"],
                ["003_Z.png", "001_A.png", "001_M.png"],
            ):
                with self.subTest(names=names):
                    with ZipFile(source, "w") as archive:
                        for name in names:
                            archive.writestr(name, b"image")
                    self.assertEqual(split.image_names(source, 1024), names)

    def test_rejects_missing_and_ambiguous_rows_before_writing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            text, output = root / "source.txt", root / "output.txt"
            names = ["Z_13800000001.png", "A_13900000002.png"]
            plans = [(output, 0, 2)]
            text.write_text("13800000001\n13700000003", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "1 张图片.*1 行 TXT"):
                split.write_paired_txt(text, plans, names)
            text.write_text("13800000001\n13800000001\n13900000002", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "TXT 第 2 行.*重复"):
                split.write_paired_txt(text, plans, names)
            with self.assertRaisesRegex(ValueError, "ZIP 第 2 张.*重复"):
                split.write_paired_txt(text, plans, [names[0], names[0]])
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
