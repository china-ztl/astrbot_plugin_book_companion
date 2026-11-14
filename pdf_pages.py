"""Extract searchable page text and preserve the rendered source for visual reading."""
import io
import shutil
import subprocess
import tempfile
from pathlib import Path
from contextlib import contextmanager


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
    converter = shutil.which("pdftoppm")
    if not converter:
        raise ValueError("PDF 导入需要 Poppler 的 pdftoppm，可将它加入 AstrBot 的 PATH。")
    with tempfile.TemporaryDirectory() as folder:
        src = Path(folder) / "source.pdf"
        src.write_bytes(content)
        prefix = Path(folder) / "page"
        for start in range(first, last + 1, 20):
            end = min(start + 19, last)
            subprocess.run([converter, "-f", str(start), "-l", str(end), "-scale-to", "2200",
                            "-jpeg", "-jpegopt", "quality=90", str(src), str(prefix)],
                           capture_output=True, timeout=180, check=True)
        pictures = {int(p.stem.split("-")[-1]): p for p in prefix.parent.glob("page-*.jpg")}
        pages = []
        for number in range(first, last + 1):
            try:
                text = reader.pages[number - 1].extract_text() or ""
            except Exception:
                text = ""
            pages.append((number, f"PDF 第 {number} 页\n{text}", pictures[number]))
        yield pages
