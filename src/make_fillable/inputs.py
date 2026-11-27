# Copyright (c) 2026 Robert August Vincent II <pillarsdotnet@gmail.com>
"""Recognise an input document by structure and render Word files to PDF.

The command line takes one input path and no format flag, so the format is
decided from the bytes on disk rather than from the file name: a PDF header,
an OOXML or ODF package, an OLE2 compound file carrying a Word stream, or RTF.
A word-processor document is handed to LibreOffice, which lays it out and
writes a PDF; the detection pipeline then runs on that PDF exactly as it runs
on a scan.
"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

# ── file signatures ───────────────────────────────────────────────────────────

PDF_MAGIC  = b"%PDF-"
ZIP_MAGIC  = b"PK\x03\x04"
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
RTF_MAGIC  = b"{\\rtf"
HEADER_BYTES = 8                   # enough for the longest signature above

# An OLE2 compound file names its streams in UTF-16LE in its directory.  A
# Word document always carries a "WordDocument" stream, which tells it apart
# from the spreadsheets and presentations that share the container format.
# The directory is a chain of sectors that may sit anywhere in the file —
# Word usually writes it last — so the name is searched for throughout.
WORD_STREAM_NAME = "WordDocument".encode("utf-16-le")
OLE2_CHUNK_BYTES = 1 << 20

OOXML_WORD_PART    = "word/document.xml"
ODF_MIMETYPE_PART  = "mimetype"
ODF_TEXT_MIMETYPE  = b"application/vnd.oasis.opendocument.text"

# ── conversion ────────────────────────────────────────────────────────────────

SOFFICE_COMMANDS      = ("soffice", "libreoffice")
CONVERSION_TIMEOUT_S  = 300


class InputKind(StrEnum):
    """The kind of document an input file turned out to be."""

    PDF = "pdf"
    WORD = "word"


class UnsupportedInputError(ValueError):
    """The input file is neither a PDF nor a word-processor document."""


class ConversionError(RuntimeError):
    """LibreOffice is missing, or it could not render the input to PDF."""


def _zip_holds_word_processor_document(path: Path) -> bool:
    """Return ``True`` when a ZIP package is an OOXML or ODF text document."""
    try:
        with zipfile.ZipFile(path) as package:
            if OOXML_WORD_PART in package.namelist():
                return True
            if ODF_MIMETYPE_PART in package.namelist():
                mimetype = package.read(ODF_MIMETYPE_PART).strip()
                return mimetype == ODF_TEXT_MIMETYPE
    except (zipfile.BadZipFile, OSError):
        return False
    return False


def _ole2_holds_word_stream(path: Path) -> bool:
    """Return ``True`` when an OLE2 file names a Word document stream."""
    overlap = len(WORD_STREAM_NAME) - 1          # a name split across chunks
    tail = b""
    with path.open("rb") as handle:
        while chunk := handle.read(OLE2_CHUNK_BYTES):
            if WORD_STREAM_NAME in tail + chunk:
                return True
            tail = chunk[-overlap:]
    return False


def sniff(path: Path) -> InputKind:
    """Return the kind of document *path* holds, judged by its structure.

    Raise :class:`UnsupportedInputError` when the file matches neither a PDF
    nor any word-processor format LibreOffice can be asked to render.
    """
    with path.open("rb") as handle:
        header = handle.read(HEADER_BYTES)

    if header.startswith(PDF_MAGIC):
        return InputKind.PDF
    if header.startswith(RTF_MAGIC):
        return InputKind.WORD
    if (header.startswith(ZIP_MAGIC)
            and _zip_holds_word_processor_document(path)):
        return InputKind.WORD
    if header.startswith(OLE2_MAGIC) and _ole2_holds_word_stream(path):
        return InputKind.WORD

    msg = (f"{path} is not a PDF and not a word-processor document "
           f"(it starts with {header[:5]!r})")
    raise UnsupportedInputError(msg)


def _find_soffice() -> str:
    """Return the path to the LibreOffice launcher, or raise."""
    for command in SOFFICE_COMMANDS:
        found = shutil.which(command)
        if found is not None:
            return found
    msg = ("reading a Word document needs LibreOffice, but neither 'soffice' "
           "nor 'libreoffice' is on PATH "
           "(Debian/Ubuntu: sudo apt install libreoffice-writer)")
    raise ConversionError(msg)


def convert_to_pdf(src: Path, work_dir: Path) -> Path:
    """Render *src* to a PDF inside *work_dir* and return that PDF's path."""
    soffice = _find_soffice()
    out_dir = work_dir / "pdf"
    out_dir.mkdir(parents=True, exist_ok=True)

    # LibreOffice allows one process per user profile.  A headless conversion
    # that collides with the copy the user already has open exits 0 having
    # written nothing at all, so point this run at a throwaway profile under
    # work_dir and leave the real one alone.
    profile = (work_dir / "lo-profile").resolve()

    # ``soffice`` is resolved to an absolute path above and every argument is
    # either a literal or a path we chose, so the subprocess-injection checks
    # do not apply here and are suppressed.
    try:
        completed = subprocess.run(  # noqa: S603
            [soffice, "--headless", "--norestore", "--invisible",
             f"-env:UserInstallation={profile.as_uri()}",
             "--convert-to", "pdf", "--outdir", str(out_dir), str(src)],
            check=False, capture_output=True, timeout=CONVERSION_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        msg = (f"LibreOffice did not finish converting {src} within "
               f"{CONVERSION_TIMEOUT_S} seconds")
        raise ConversionError(msg) from exc

    produced = sorted(out_dir.glob("*.pdf"))
    if not produced:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        msg = (f"LibreOffice could not convert {src} to PDF "
               f"(exit status {completed.returncode})"
               f"{': ' + detail if detail else ''}")
        raise ConversionError(msg)
    return produced[0]
