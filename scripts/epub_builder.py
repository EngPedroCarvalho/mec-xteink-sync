from pathlib import Path
import html
import posixpath
import re
from urllib.parse import unquote
import uuid
import zipfile


def _clean_href(href: str) -> str:
    no_query = href.split("#", 1)[0].split("?", 1)[0]
    decoded = unquote(no_query).lstrip("/")
    normalized = posixpath.normpath(decoded)
    if normalized in ("", ".", ".."):
        return ""
    while normalized.startswith("../"):
        normalized = normalized[3:]
    return normalized.lstrip("/")


def _ensure_xhtml_bytes(raw: bytes, media_type: str, fallback_title: str) -> bytes:
    mt = (media_type or "").lower()
    if "html" not in mt and "xml" not in mt:
        return raw

    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        body_html = f"<p>{html.escape(fallback_title)}</p>"
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
            '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="pt">\n'
            "<head><meta charset=\"utf-8\"/><title>"
            f"{html.escape(fallback_title)}</title></head>\n"
            f"<body>{body_html}</body>\n</html>\n"
        ).encode("utf-8")

    body_match = re.search(r"<body[^>]*>(.*?)</body>", text, flags=re.IGNORECASE | re.DOTALL)
    if body_match:
        inner = body_match.group(1).strip() or f"<p>{html.escape(fallback_title)}</p>"
    else:
        inner = re.sub(r"</?(?:html|head|meta|link)[^>]*>", "", text, flags=re.IGNORECASE).strip()
        if not inner:
            inner = f"<p>{html.escape(fallback_title)}</p>"

    # Corrige tags auto-fechadas comuns de HTML5 (ex.: <br>, <hr>, <img>) para XHTML válido
    inner = re.sub(r"<(br|hr)(\s[^>]*)?>", r"<\1\2/>", inner, flags=re.IGNORECASE)
    inner = re.sub(r"(<img\b[^>]*?)(?<!/)>", r"\1/>", inner, flags=re.IGNORECASE)

    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="pt">\n'
        "<head>\n"
        '  <meta http-equiv="Content-Type" content="application/xhtml+xml; charset=utf-8"/>\n'
        f"  <title>{html.escape(fallback_title)}</title>\n"
        "</head>\n"
        "<body>\n"
        f"{inner}\n"
        "</body>\n"
        "</html>\n"
    ).encode("utf-8")


def _guess_media_type(href: str, declared: str | None) -> str:
    if declared and declared.strip():
        clean_mt = declared.split(";", 1)[0].strip().lower()
        if clean_mt == "text/html":
            return "application/xhtml+xml"
        return clean_mt

    ext = posixpath.splitext(href.lower())[1]
    mapping = {
        ".xhtml": "application/xhtml+xml",
        ".html": "application/xhtml+xml",
        ".htm": "application/xhtml+xml",
        ".css": "text/css",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".svg": "image/svg+xml",
        ".webp": "image/webp",
        ".ttf": "font/ttf",
        ".otf": "font/otf",
        ".woff": "font/woff",
        ".woff2": "font/woff2",
    }
    return mapping.get(ext, "application/octet-stream")


def write_epub(
    epub_path: Path,
    title: str,
    files_in_oebps: dict[str, bytes],
    spine_items: list[tuple[str, str, str]],
    resource_items: list[tuple[str, str, str]],
    toc_entries: list[tuple[str, str]],
) -> None:
    epub_path.parent.mkdir(parents=True, exist_ok=True)
    book_uuid = f"urn:uuid:{uuid.uuid4()}"
    safe_title = html.escape((title or "Livro MEC").strip())

    normalized_files: dict[str, bytes] = {}
    for k, v in files_in_oebps.items():
        ck = _clean_href(k)
        if ck:
            normalized_files[ck] = v

    manifest_entries: list[tuple[str, str, str]] = []
    spine_ids: list[str] = []
    used_ids: set[str] = {"ncx"}

    def alloc_id(base: str) -> str:
        clean_base = re.sub(r"[^A-Za-z0-9_-]", "_", base) or "item"
        if clean_base[0].isdigit():
            clean_base = f"i_{clean_base}"
        cand = clean_base
        n = 1
        while cand in used_ids:
            cand = f"{clean_base}_{n}"
            n += 1
        used_ids.add(cand)
        return cand

    for idx, (item_id, href, media_type) in enumerate(spine_items):
        chref = _clean_href(href)
        if not chref or chref not in normalized_files:
            continue
        mt = _guess_media_type(chref, media_type)
        content = _ensure_xhtml_bytes(normalized_files[chref], mt, f"{title} - Parte {idx + 1}")
        normalized_files[chref] = content
        mid = alloc_id(item_id or f"chapter_{idx}")
        manifest_entries.append((mid, chref, mt))
        spine_ids.append(mid)

    # Garante que todo ficheiro presente em normalized_files entre no manifest
    known_hrefs = {href for _, href, _ in manifest_entries}
    for idx, (res_id, href, media_type) in enumerate(resource_items):
        chref = _clean_href(href)
        if not chref or chref not in normalized_files or chref in known_hrefs:
            continue
        mt = _guess_media_type(chref, media_type)
        mid = alloc_id(res_id or f"res_{idx}")
        manifest_entries.append((mid, chref, mt))
        known_hrefs.add(chref)

    for idx, chref in enumerate(sorted(normalized_files.keys())):
        if chref not in known_hrefs:
            mt = _guess_media_type(chref, None)
            mid = alloc_id(f"extra_{idx}")
            manifest_entries.append((mid, chref, mt))
            known_hrefs.add(chref)

    # Se por algum motivo o spine ficou vazio mas há itens XHTML, popula o spine
    if not spine_ids:
        for mid, chref, mt in manifest_entries:
            if "html" in mt or "xml" in mt:
                spine_ids.append(mid)

    manifest_xml = "\n".join(
        f'    <item id="{mid}" href="{html.escape(chref)}" media-type="{html.escape(mt)}"/>'
        for mid, chref, mt in manifest_entries
    )
    spine_xml = "\n".join(f'    <itemref idref="{sid}"/>' for sid in spine_ids)

    valid_toc = []
    for idx, (label, href) in enumerate(toc_entries):
        chref = _clean_href(href)
        if chref and chref in normalized_files:
            valid_toc.append((html.escape((label or f"Capítulo {idx + 1}").strip()), chref))
    if not valid_toc and manifest_entries:
        first_html = next(
            (chref for _, chref, mt in manifest_entries if "html" in mt or "xml" in mt),
            manifest_entries[0][1],
        )
        valid_toc.append((safe_title, first_html))

    nav_points_xml = []
    for idx, (label, chref) in enumerate(valid_toc, start=1):
        nav_points_xml.append(
            f'    <navPoint id="navPoint-{idx}" playOrder="{idx}">\n'
            f"      <navLabel><text>{label}</text></navLabel>\n"
            f'      <content src="{html.escape(chref)}"/>\n'
            f"    </navPoint>"
        )

    toc_ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="{book_uuid}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{safe_title}</text></docTitle>\n"
        "  <navMap>\n"
        + "\n".join(nav_points_xml)
        + "\n  </navMap>\n</ncx>\n"
    )

    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">\n'
        f"    <dc:title>{safe_title}</dc:title>\n"
        f'    <dc:identifier id="BookId">{book_uuid}</dc:identifier>\n'
        "    <dc:language>pt</dc:language>\n"
        "  </metadata>\n"
        "  <manifest>\n"
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n'
        f"{manifest_xml}\n"
        "  </manifest>\n"
        '  <spine toc="ncx">\n'
        f"{spine_xml}\n"
        "  </spine>\n"
        "</package>\n"
    )

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )

    with zipfile.ZipFile(epub_path, "w") as zf:
        # mimetype deve ser o primeiro ficheiro e sem compressão (STORED)
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.ncx", toc_ncx.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        for chref, blob in normalized_files.items():
            zf.writestr(f"OEBPS/{chref}", blob, compress_type=zipfile.ZIP_DEFLATED)
