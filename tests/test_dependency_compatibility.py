from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ROOT / "packages"


def test_vnstock_chart_adapter_is_pinned_to_compatible_release() -> None:
    req_path = ROOT / "requirements.txt"
    requirements = req_path.read_text(encoding="utf-8")

    assert ("vnstock==4.0.2" in requirements or "v4.0.2" in requirements)
    assert "vnstock_ezchart==0.0.3" in requirements
    assert "--find-links packages" in requirements


def test_vendored_wheels_cover_pypi_removed_packages() -> None:
    # vnstock, vnai and vnstock-ezchart are no longer installable from PyPI.
    for name in (
        "vnai-2.4.8-py3-none-any.whl",
        "vnstock-4.0.2-py3-none-any.whl",
        "vnstock_ezchart-0.0.3-py3-none-any.whl",
    ):
        assert (PACKAGES / name).is_file(), f"missing vendored wheel packages/{name}"


def test_vnstock_ezchart_shim_exposes_mplot() -> None:
    wheel = PACKAGES / "vnstock_ezchart-0.0.3-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        assert "vnstock_ezchart/__init__.py" in names
        assert "vnstock_ezchart/mplot.py" in names
        assert "class MPlot" in zf.read("vnstock_ezchart/mplot.py").decode("utf-8")
        metadata = zf.read("vnstock_ezchart-0.0.3.dist-info/METADATA").decode("utf-8")
        assert "Version: 0.0.3" in metadata
        # The shim must not pull extra dependencies that may also be gone.
        assert "Requires-Dist" not in metadata
