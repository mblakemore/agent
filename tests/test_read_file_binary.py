"""read_file on files that are not text: binary and PDF files are refused with a short
error instead of pages of replacement characters."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools import file as file_tool
from tools import read_file as read_file_tool


def test_binary_file_is_refused(tmp_path):
    p = tmp_path / "blob.bin"
    p.write_bytes(os.urandom(4000) + b"\x00" + os.urandom(4000))
    out = read_file_tool.fn(str(p))
    assert out.startswith("Error:")
    assert "binary" in out and "8001 bytes" in out
    assert len(out) < 300


def test_pdf_is_refused_with_read_pdf_hint(tmp_path):
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n")
    out = file_tool.fn(action="read", path=str(p))
    assert out.startswith("Error:") and "read_pdf" in out


def test_utf8_text_is_unchanged(tmp_path):
    p = tmp_path / "t.txt"
    p.write_text("héllo\nwörld\n", encoding="utf-8")
    out = read_file_tool.fn(str(p))
    assert out == f"[{p}: lines 1-2 of 2]\n   1  héllo\n   2  wörld\n"


def test_nul_after_sniff_window_still_reads_as_text(tmp_path):
    p = tmp_path / "late.txt"
    p.write_bytes(b"a\n" * 5000 + b"\x00")
    out = read_file_tool.fn(str(p), 1, 2)
    assert not out.startswith("Error:")
