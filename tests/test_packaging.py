# tests/test_packaging.py
"""Согласованность зависимостей и сообщений сборки (v1.7.0)."""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _read(name, encoding="utf-8"):
    with open(os.path.join(ROOT, name), "r", encoding=encoding) as handle:
        return handle.read()


def _requirement_names(text):
    names = []
    for line in text.splitlines():
        value = line.split("#", 1)[0].strip().lower()
        if value:
            names.append(value)
    return names


class RequirementsTests(unittest.TestCase):
    def test_base_requirements_do_not_pull_optional_or_unused_packages(self):
        names = _requirement_names(_read("requirements.txt"))
        self.assertNotIn("pystray", names, "pystray нигде не используется")
        self.assertNotIn(
            "numpy", names,
            "numpy нужен только EasyOCR (requirements-easyocr.txt)",
        )
        self.assertIn("pillow", names)
        self.assertIn("requests", names)
        self.assertIn("pynput", names)

    def test_easyocr_requirements_keep_numpy(self):
        names = _requirement_names(_read("requirements-easyocr.txt"))
        self.assertIn("numpy", names)
        self.assertIn("easyocr", names)

    def test_windows_ocr_packages_are_present(self):
        names = _requirement_names(_read("requirements.txt"))
        for package in (
            "winrt-runtime",
            "winrt-windows.media.ocr",
            "winrt-windows.graphics.imaging",
        ):
            self.assertIn(package, names)


class BuildMessageTests(unittest.TestCase):
    def test_build_does_not_promise_gitkeep_in_empty_data_dir(self):
        script = _read("build.ps1", encoding="utf-8-sig")
        self.assertNotIn("только .gitkeep", script)
        self.assertIn("data\\  (пустая)", script)
        # .gitkeep действительно удаляется перед упаковкой ZIP.
        self.assertIn('".gitkeep"', script)

    def test_build_keeps_utf8_bom(self):
        with open(os.path.join(ROOT, "build.ps1"), "rb") as handle:
            raw = handle.read(3)
        self.assertEqual(raw, b"\xef\xbb\xbf")


if __name__ == "__main__":
    unittest.main()
