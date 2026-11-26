"""Import textual ebook chapters in reading order, including intra-document TOC links."""
import io
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

from lxml import etree

from .store import chapter_heading, sized_sections

MAX_EXPANDED = 192 * 1024 * 1024


def xml(data):
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    return etree.fromstring(data, parser)


def tag(node):
    return etree.QName(node).localname.lower() if isinstance(node.tag, str) else ""


def label(node):
    return " ".join("".join(node.itertext()).split())


def target(base, href):
    url = urlsplit(href)
    if url.scheme or url.netloc:
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(url.path))) if url.path else base
    return path, unquote(url.fragment)


def toc_links(archive, items, spine):
    from collections import defaultdict
    siblings = defaultdict(list)
    links = {}
    for path, item in items.values():
        if "nav" in item.get("properties", "").split():
            root = xml(archive.read(path))
            for nav in root.xpath('//*[local-name()="nav"]'):
                if "toc" in nav.get("{http://www.idpf.org/2007/ops}type", "").split() or nav.get("role") == "doc-toc":
                    for a in nav.xpath('.//*[local-name()="a"][@href]'):
                        li = next((n for n in a.iterancestors() if tag(n) == "li"), None)
                        if li is not None:
                            siblings[li.getparent()].append((target(path, a.get("href")), label(a)))
                        links.setdefault(target(path, a.get("href")), (label(a), sum(tag(n) == "li" for n in a.iterancestors())))
    if not links and spine.get("toc") in items:
        path, _ = items[spine.get("toc")]
        for point in xml(archive.read(path)).xpath('//*[local-name()="navPoint"]'):
            content = point.find("{*}content")
            name = point.find("{*}navLabel")
            if content is not None and name is not None:
                siblings[point.getparent()].append((target(path, content.get("src", "")), label(name)))
                links.setdefault(target(path, content.get("src", "")), (label(name), sum(tag(n) == "navpoint" for n in point.iterancestors())))
    # A numbered chapter identifies the chapter level even below a part or volume.
    levels = [depth for name, depth in links.values() if chapter_heading(name)]
    level = min(levels) if levels else min((d for _, d in links.values()), default=0)
    # Bare numeral siblings can be chapters, but numbered sections below an
    # explicit chapter must remain part of that chapter.
    numbered = set()
    if not levels:
        for group in siblings.values():
            numbers = [(key, name) for key, name in group
                       if re.fullmatch(r"[一二三四五六七八九十百〇零两]+|[0-9]+", name)]
            if len(numbers) >= 2 and numbers[0][1] in {"一", "1", "01"}:
                numbered.update(key for key, _ in numbers)
    result = {}
    for key, (name, depth) in links.items():
        if not key or not name:
            continue
        coarse = name.casefold() in {"start", "开始", "正文", "text", "目录", "contents"} or re.match(
            r"^(?:[上中下][篇卷部]|第[零〇一二三四五六七八九十百0-9]+[篇卷部]|part\s|volume\s)", name, re.I)
        subsection = re.match(r"^\d+\.\d+|^第[零〇一二三四五六七八九十百0-9]+节", name)
        role = "part" if coarse or depth < level else "section" if depth > level or subsection else "chapter"
        result[key] = name, "chapter" if key in numbered else role
    return result


def _is_toc_document(body, path):
    """识别正文流里的目录页（如全书目录、分卷目录）：大量指向其他文件的超链接且几乎没有正文。"""
    anchors = body.xpath('.//*[local-name()="a"][@href]')
    internal = []
    for a in anchors:
        dest = target(path, a.get("href", ""))
        if dest and (dest[0] != path or dest[1]):
            internal.append(a)
    if len(internal) < 4:
        return False
    total_text = "".join("".join(body.itertext()).split())
    if not total_text:
        return True
    link_text = "".join("".join("".join(a.itertext()).split()) for a in internal)
    heading_text = "".join(
        "".join("".join(h.itertext()).split())
        for h in body.xpath('.//*[local-name()="h1" or local-name()="h2" or local-name()="h3"]')
    )
    link_ratio = len(link_text) / max(1, len(total_text))
    non_link_chars = max(0, len(total_text) - len(link_text) - len(heading_text))
    return link_ratio >= 0.55 or (len(internal) >= 6 and non_link_chars < 120)


def _is_pure_link_node(node, path, text):
    """判断段落/标题节点本身是否只包着一个目录跳转链接，避免把目录行当成正文分章标题。"""
    if not text:
        return False
    anchors = node.xpath('.//*[local-name()="a"][@href]')
    if not anchors:
        return False
    linked = " ".join(label(a) for a in anchors if target(path, a.get("href", ""))).strip()
    return bool(linked) and linked == text


def epub_chapters(content, size=6000):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        if sum(i.file_size for i in archive.infolist()) > MAX_EXPANDED:
            raise ValueError("电子书解压后过大")
        container = xml(archive.read("META-INF/container.xml"))
        package = container.find(".//{*}rootfile").get("full-path")
        root = xml(archive.read(package))
        items = {i.get("id"): (target(package, i.get("href"))[0], i)
                 for i in root.findall("./{*}manifest/{*}item")}
        spine = root.find("{*}spine")
        if spine is None:
            raise ValueError("缺少电子书阅读顺序")
        links = toc_links(archive, items, spine)
        chapter_files = {p for (p, _), (_, role) in links.items() if role == "chapter"}
        excluded = set()
        for ref in root.findall("./{*}guide/{*}reference"):
            if ref.get("type") not in {"toc", "copyright-page"}:
                continue
            dest = target(package, ref.get("href", ""))
            if dest and (not dest[1] or dest[0] not in chapter_files):
                excluded.add(dest[0])
        excluded.update(path for (path, fragment), (name, _) in links.items()
                        if not fragment and name.casefold() in {"版权页", "版權頁", "copyright", "copyright page", "目录", "目錄", "table of contents"})
        chapters, parts = [], []
        current = ""
        def start(title):
            nonlocal current
            body = "".join(parts).strip()
            if body and body != current:
                chapters.append((current, body))
            parts.clear()
            current = title

        def mark(entry, visible=""):
            name, role = entry
            if role != "section":
                start(name if role == "chapter" else "")
            if role == "section" and name != visible:
                parts.extend(("\n", name, "\n"))

        for ref in spine.findall("{*}itemref"):
            path, item = items[ref.get("idref")]
            if path in excluded or "nav" in item.get("properties", "").split() or item.get("media-type") not in ("text/html", "application/xhtml+xml"):
                continue
            document = xml(archive.read(path))
            body = document.find(".//{*}body")
            if body is None or _is_toc_document(body, path):
                continue
            if (path, "") in links:
                mark(links[path, ""])
            headings = [n for n in body.iter() if tag(n) in ("h1", "h2")]
            level = "h1" if any(tag(n) == "h1" for n in headings) else "h2"

            def visit(node):
                kind = tag(node)
                if not kind or kind in ("script", "style", "nav"):
                    return
                entry = next((links[path, a] for a in (node.get("id"), node.get("name"))
                              if a and (path, a) in links), None)
                if entry:
                    mark(entry, label(node) if kind in ("a","p","h1","h2","h3") else "")
                elif kind in ("p", "h1", "h2", "h3"):
                    line = label(node)
                    if not _is_pure_link_node(node, path, line):
                        if chapter_heading(line) and not (current and (current.startswith(line) or line.startswith(current))):
                            start(line)
                        elif not links and kind == level and line and not re.match(r"^\d+\.\d+", line):
                            start(line)
                block = kind in ("p", "div", "section", "li", "br", "tr", "blockquote", "h1", "h2", "h3", "h4")
                if block:
                    parts.append("\n")
                if node.text:
                    parts.append(node.text)
                for child in node:
                    visit(child)
                    if child.tail:
                        parts.append(child.tail)
                if block:
                    parts.append("\n")
            visit(body)
            parts.append("\n")
        start("")
        if not chapters:
            raise ValueError("未找到可读取的文字正文")
        return sized_sections(chapters, size)


def read_ebook(content, fmt, size=6000):
    if fmt == "epub":
        return epub_chapters(content, size)
    if fmt not in ("azw3", "mobi"):
        raise ValueError("不支持的电子书格式")
    converter = shutil.which("ebook-convert")
    if not converter and os.name == "nt":
        candidate = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Calibre2/ebook-convert.exe"
        if candidate.is_file():
            converter = str(candidate)
    if not converter:
        raise ValueError("导入 AZW3/MOBI 需要在 AstrBot 主机安装 calibre（ebook-convert）")
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / ("book." + fmt)
        output = Path(directory) / "book.epub"
        source.write_bytes(content)
        result = subprocess.run([converter, str(source), str(output)], cwd=directory,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=240, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode or not output.is_file():
            raise ValueError("calibre 无法转换，请确认文件完整且无 DRM 保护")
        return epub_chapters(output.read_bytes(), size)
