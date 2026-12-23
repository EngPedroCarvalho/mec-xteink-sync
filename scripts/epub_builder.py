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
            '<head><meta charset="utf-8"/><title>'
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


def _detect_image_ext_and_mime(cover_bytes: bytes, declared_mime: str | None = None) -> tuple[str, str]:
    dm = (declared_mime or "").split(";", 1)[0].strip().lower()
    if cover_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if cover_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if cover_bytes.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if cover_bytes.startswith(b"RIFF") and cover_bytes[8:12] == b"WEBP":
        return ".webp", "image/webp"

    if dm in {"image/jpeg", "image/jpg"}:
        return ".jpg", "image/jpeg"
    if dm == "image/png":
        return ".png", "image/png"
    if dm == "image/gif":
        return ".gif", "image/gif"
    if dm == "image/webp":
        return ".webp", "image/webp"
    return ".jpg", "image/jpeg"


def write_epub(
    epub_path: Path,
    title: str,
    files_in_oebps: dict[str, bytes],
    spine_items: list[tuple[str, str, str]],
    resource_items: list[tuple[str, str, str]],
    toc_entries: list[tuple[str, str]],
    author: str | None = None,
    publisher: str | None = None,
    published_year: str | None = None,
    cover_bytes: bytes | None = None,
    cover_mime: str | None = None,
) -> None:
    epub_path.parent.mkdir(parents=True, exist_ok=True)
    book_uuid = f"urn:uuid:{uuid.uuid4()}"
    safe_title = html.escape((title or "Livro MEC").strip())
    clean_author = (author or "").strip()
    clean_publisher = (publisher or "").strip()
    clean_year = (published_year or "").strip()

    normalized_files: dict[str, bytes] = {}
    for k, v in files_in_oebps.items():
        ck = _clean_href(k)
        if ck:
            normalized_files[ck] = v

    cover_item_id: str | None = None
    cover_page_id: str | None = None
    cover_page_href: str | None = None

    if cover_bytes:
        cover_ext, cover_mt = _detect_image_ext_and_mime(cover_bytes, cover_mime)
        cover_href = f"images/cover{cover_ext}"
        normalized_files[cover_href] = cover_bytes
        cover_item_id = "cover-image"

        cover_page_href = "cover.xhtml"
        cover_page_id = "cover-page"
        cover_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
            '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="pt">\n'
            "<head>\n"
            '  <meta http-equiv="Content-Type" content="application/xhtml+xml; charset=utf-8"/>\n'
            f"  <title>Capa - {safe_title}</title>\n"
            "</head>\n"
            '<body style="margin:0;padding:0;text-align:center;">\n'
            f'  <div><img src="{html.escape(cover_href)}" alt="{safe_title}" style="max-width:100%;max-height:100%;"/></div>\n'
            "</body>\n"
            "</html>\n"
        ).encode("utf-8")
        normalized_files[cover_page_href] = cover_xhtml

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

    if cover_item_id and cover_page_id and cover_page_href:
        cover_img_href = next(k for k in normalized_files if k.startswith("images/cover."))
        used_ids.add(cover_item_id)
        used_ids.add(cover_page_id)
        manifest_entries.append((cover_item_id, cover_img_href, _guess_media_type(cover_img_href, cover_mime)))
        manifest_entries.append((cover_page_id, cover_page_href, "application/xhtml+xml"))
        spine_ids.append(cover_page_id)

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
    if cover_page_href:
        valid_toc.append(("Capa", cover_page_href))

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

    metadata_lines = [
        f"    <dc:title>{safe_title}</dc:title>",
        f'    <dc:identifier id="BookId">{book_uuid}</dc:identifier>',
        "    <dc:language>pt</dc:language>",
    ]
    if clean_author:
        metadata_lines.append(f'    <dc:creator opf:role="aut">{html.escape(clean_author)}</dc:creator>')
    if clean_publisher:
        metadata_lines.append(f"    <dc:publisher>{html.escape(clean_publisher)}</dc:publisher>")
    if clean_year:
        metadata_lines.append(f"    <dc:date>{html.escape(clean_year)}</dc:date>")
    if cover_item_id:
        metadata_lines.append(f'    <meta name="cover" content="{cover_item_id}"/>')

    content_opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">\n'
        + "\n".join(metadata_lines)
        + "\n  </metadata>\n"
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
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )

    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.ncx", toc_ncx.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        for chref, blob in normalized_files.items():
            zf.writestr(f"OEBPS/{chref}", blob, compress_type=zipfile.ZIP_DEFLATED)
