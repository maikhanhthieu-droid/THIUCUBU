#!/usr/bin/env python3
"""Build the vendored ``vnstock_ezchart`` 0.0.3 compatibility wheel.

vnstock 4.0.2 declares ``Requires-Dist: vnstock_ezchart>=0.0.3`` and imports
``vnstock_ezchart.mplot.MPlot`` from ``vnstock.common.viz`` at import time.
Since 2026-11-10 the ``vnstock-ezchart`` project on PyPI is quarantined (no
downloadable files), so ``pip install -r requirements.txt`` fails on CI.

THIEUCUBU never uses vnstock charting, so a tiny shim that only satisfies the
dependency and the import is enough. Run from the repository root:

    python scripts/build_vnstock_ezchart_shim.py
"""

from __future__ import annotations

import base64
import hashlib
import zipfile
from pathlib import Path

NAME = "vnstock_ezchart"
VERSION = "0.0.3"
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "packages" / f"{NAME}-{VERSION}-py3-none-any.whl"
DIST_INFO = f"{NAME}-{VERSION}.dist-info"

FILES: dict[str, str] = {
    f"{NAME}/__init__.py": (
        '"""Minimal compatibility shim for vnstock 4.0.2 (charting unused)."""\n'
        f'__version__ = "{VERSION}"\n'
        "from vnstock_ezchart.mplot import MPlot\n"
        '__all__ = ["MPlot", "__version__"]\n'
    ),
    f"{NAME}/mplot.py": (
        "class MPlot:\n"
        '    """Placeholder: THIEUCUBU does not render vnstock charts."""\n'
        "\n"
        "    def __getattr__(self, name):\n"
        "        def _unsupported(*args, **kwargs):\n"
        '            raise NotImplementedError("vnstock_ezchart charting is stubbed out in THIEUCUBU")\n'
        "\n"
        "        return _unsupported\n"
    ),
    f"{DIST_INFO}/METADATA": (
        "Metadata-Version: 2.1\n"
        f"Name: {NAME}\n"
        f"Version: {VERSION}\n"
        "Summary: Minimal compatibility shim for vnstock 4.0.2 (THIEUCUBU)\n"
        "Requires-Python: >=3.10\n"
    ),
    f"{DIST_INFO}/WHEEL": (
        "Wheel-Version: 1.0\n"
        "Generator: thieucubu-shim\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ),
    f"{DIST_INFO}/top_level.txt": f"{NAME}\n",
}

# Fixed timestamp keeps the wheel byte-for-byte reproducible.
_ZIP_DATE = (2026, 1, 1, 0, 0, 0)


def _write(zf: zipfile.ZipFile, rel: str, data: bytes) -> None:
    info = zipfile.ZipInfo(rel, date_time=_ZIP_DATE)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    zf.writestr(info, data)


def build(out: Path = OUT) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    records: list[str] = []
    with zipfile.ZipFile(out, "w") as zf:
        for rel, content in FILES.items():
            data = content.encode("utf-8")
            _write(zf, rel, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            records.append(f"{rel},sha256={digest},{len(data)}")
        record_path = f"{DIST_INFO}/RECORD"
        records.append(f"{record_path},,")
        _write(zf, record_path, ("\n".join(records) + "\n").encode("utf-8"))
    return out


if __name__ == "__main__":
    path = build()
    print(f"Built {path.relative_to(ROOT)} ({path.stat().st_size} bytes)")
