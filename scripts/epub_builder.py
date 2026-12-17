from pathlib import Path
from typing import Iterable, Tuple
from xml.sax.saxutils import escape
import zipfile


CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def build_content_opf(
    title: str,
    spine_items: Iterable[Tuple[str, str, str]],
    resource_items: Iterable[Tuple[str, str, str]],
) -> str:
    safe_title = escape(title)
    manifest_lines = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
    ]
    spine_refs = []

    for item_id, href, media_type in spine_items:
        manifest_lines.append(f'<item id="{item_id}" href="{href}" media-type="{media_type}"/>')
        spine_refs.append(f'<itemref idref="{item_id}"/>')

    for res_id, href, media_type in resource_items:
        manifest_lines.append(f'<item id="{res_id}" href="{href}" media-type="{media_type}"/>')

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="BookId">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="BookId">urn:uuid:{safe_title.replace(" ", "-").lower()}</dc:identifier>
    <dc:title>{safe_title}</dc:title>
    <dc:language>pt-BR</dc:language>
  </metadata>
  <manifest>
    {chr(10).join(manifest_lines)}
  </manifest>
  <spine>
    {chr(10).join(spine_refs)}
  </spine>
</package>
"""


def build_nav_xhtml(title: str, toc_entries: Iterable[Tuple[str, str]]) -> str:
    safe_title = escape(title)
    items = "\n".join(
        f'        <li><a href="{href}">{escape(label)}</a></li>'
        for label, href in toc_entries
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head>
  <title>{safe_title}</title>
  <meta charset="utf-8"/>
</head>
<body>
  <nav epub:type="toc" id="toc">
    <h1>Sumário</h1>
    <ol>
{items}
    </ol>
  </nav>
</body>
</html>
"""


def write_epub(
    output_path: Path,
    title: str,
    files_in_oebps: dict[str, bytes],
    spine_items,
    resource_items,
    toc_entries,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", CONTAINER_XML.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", build_nav_xhtml(title, toc_entries).encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        opf = build_content_opf(title, spine_items, resource_items)
        zf.writestr("OEBPS/content.opf", opf.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

        for rel_path, content in files_in_oebps.items():
            zf.writestr(f"OEBPS/{rel_path.lstrip('/')}", content, compress_type=zipfile.ZIP_DEFLATED)

    return output_path
