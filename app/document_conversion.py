"""document conversion primitives."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import env


def _soffice() -> str | None:
    candidates = [
        env("SOFFICE_BIN"),
        shutil.which("soffice"),
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def convert_pdf(docx_path: Path) -> Path | None:
    """LibreOffice when present, else the app image as a converter (dev only)."""
    soffice = _soffice()
    if soffice:
        # Its own profile each time: CV and letter convert at once, and LibreOffice refuses
        # (without saying so) to run twice on one profile.
        with tempfile.TemporaryDirectory(prefix="jobcraft-office-") as profile:
            subprocess.run(
                [
                    soffice,
                    f"-env:UserInstallation=file://{profile}",
                    "--headless",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(docx_path.parent),
                    str(docx_path),
                ],
                check=True,
                timeout=180,
                capture_output=True,
                # The document may be a member's own template. Never pass the
                # server's model, mail or bootstrap credentials to the reader.
                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": profile, "TMPDIR": profile, "LANG": "C.UTF-8"},
            )
        pdf = docx_path.with_suffix(".pdf")
        return pdf if pdf.exists() else None
    if shutil.which("docker"):
        image = env("DOC_PDF_IMAGE")
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "-v",
                f"{docx_path.parent}:/work",
                image,
                "soffice",
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                "/work",
                f"/work/{docx_path.name}",
            ],
            check=True,
            timeout=300,
            capture_output=True,
        )
        pdf = docx_path.with_suffix(".pdf")
        return pdf if pdf.exists() else None
    return None
