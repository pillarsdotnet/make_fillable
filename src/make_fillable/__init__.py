# Copyright (c) 2026 Robert August Vincent II <pillarsdotnet@gmail.com>
"""make_fillable — turn a form PDF or Word document into a fillable PDF."""

from .core import main, process, process_pdf
from .inputs import ConversionError, InputKind, UnsupportedInputError, sniff

__all__ = [
    "ConversionError",
    "InputKind",
    "UnsupportedInputError",
    "main",
    "process",
    "process_pdf",
    "sniff",
]
__version__ = "1.1.0"
