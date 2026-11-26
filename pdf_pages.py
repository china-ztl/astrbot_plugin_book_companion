"""Extract searchable page text and preserve the rendered source for visual reading."""
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from contextlib import contextmanager


def _find_pdftoppm():
    converter = shutil.which("pdftoppm")
    if converter:
        return converter
    names = ("pdftoppm.exe", "pdftoppm.cmd", "pdftoppm") if os.name == "nt" else ("pdftoppm",)
    roots = []
    poppler_env = os.environ.get("POPPLER_PATH", "").strip()
    if poppler_env:
        env_path = Path(poppler_env)
        roots.extend((env_path, env_path / "Library" / "bin", env_path / "bin"))
    cwd_bin = Path.cwd() / "bin"
    roots.extend((
        cwd_bin / "poppler" / "Library" / "bin",
        cwd_bin / "poppler" / "bin",
        cwd_bin,
    ))
    if cwd_bin.is_dir():
        for folder in sorted(cwd_bin.glob("poppler*"), reverse=True):
            if folder.is_dir():
                roots.extend((folder / "Library" / "bin", folder / "bin"))
    roots.extend((
        Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin"),
        Path(sys.executable).resolve().parent,
    ))
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                base_path = Path(base)
                roots.extend((
                    base_path / "poppler" / "Library" / "bin",
                    base_path / "poppler" / "bin",
                ))
        roots.extend((Path("C:/poppler/Library/bin"), Path("C:/poppler/bin")))
    seen = set()
    for folder in roots:
        key = str(folder).lower() if os.name == "nt" else str(folder)
        if key in seen:
            continue
        seen.add(key)
        for name in names:
            candidate = folder / name
            if candidate.is_file():
                return str(candidate)
    return None


@contextmanager
def read_pages(content, first, last):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("请先提供已解锁的 PDF。")
    total = len(reader.pages)
    last = last or total
    if not 1 <= first <= last <= total:
        raise ValueError(f"页码范围应在 1 至 {total} 之间（PDF 物理页）。")
    if last - first >= 1000:
        raise ValueError("每次最多导入 1000 页，请缩小页码范围。")
    converter = _find_pdftoppm()
    if not converter:
        raise ValueError("PDF 导入需要 Poppler 的 pdftoppm，可将它加入 AstrBot 的 PATH，或放入 AstrBot 目录下的 bin/poppler。")
    with tempfile.TemporaryDirectory() as folder:
        src = Path(folder) / "source.pdf"
        src.write_bytes(content)
        prefix = Path(folder) / "page"
        for start in range(first, last + 1, 20):
            end = min(start + 19, last)
            subprocess.run([converter, "-f", str(start), "-l", str(end), "-scale-to", "2200",
                            "-jpeg", "-jpegopt", "quality=90", str(src), str(prefix)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=180, check=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        pictures = {int(p.stem.split("-")[-1]): p for p in prefix.parent.glob("page-*.jpg")}
        pages = []
        for number in range(first, last + 1):
            try:
                text = reader.pages[number - 1].extract_text() or ""
            except Exception:
                text = ""
            pages.append((number, f"PDF 第 {number} 页\n{text}", pictures[number]))
        yield pages
