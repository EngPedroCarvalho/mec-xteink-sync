from datetime import datetime, timezone
import os
from pathlib import Path
import re
from urllib.parse import quote, urljoin
import requests
from epub_builder import write_epub
from drive_manager import (
    book_exists_in_folder,
    get_drive_service,
    upload_epub_to_folder,
)

CANDIDATE_RENTAL_PATHS = [
    "/api/backend/rentals",
    "/api/backend/loans",
    "/api/backend/my-books",
    "/api/backend/user/rentals",
    "/api/backend/user/books",
]


def build_headers(token: str, base_url: str) -> dict[str, str]:
    clean_token = token.strip()
    if clean_token.lower().startswith("bearer "):
        clean_token = clean_token[7:].strip()
    return {
        "Authorization": f"Bearer {clean_token}",
        "Cookie": f"auth_token={clean_token}",
        "Accept": "*/*",
        "Referer": f"{base_url}/",
    }


def resolve_base_url() -> str:
    raw = (os.environ.get("MEC_BASE_URL") or "").strip()
    match = re.search(r"(?:https?://)?([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})", raw)
    if match:
        host = match.group(1).strip(".")
        return f"https://{host}"
    return "https://meclivros.mec.gov.br"


def is_explicitly_inactive(item: dict) -> bool:
    status = str(item.get("status") or item.get("state") or item.get("situation") or "").strip().lower()
    if status in {"expired", "returned", "finished", "cancelled", "canceled", "inactive", "expirado", "devolvido", "encerrado"}:
        return True
    if item.get("returned_at") is not None:
        return True
    if "days_remaining" in item and isinstance(item["days_remaining"], (int, float)) and item["days_remaining"] <= 0:
        return True
    if item.get("is_expired") is True or item.get("expired") is True or item.get("active") is False:
        return True

    for field in ("expires_at", "expiration_date", "due_date", "end_date", "expiresAt", "dueDate", "endDate"):
        raw_val = item.get(field)
        if not raw_val:
            continue
        try:
            dt = datetime.fromisoformat(str(raw_val).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= dt:
                return True
        except ValueError:
            pass

    return False


def extract_book_id(item: dict) -> str:
    for key in ("book_id", "bookId", "livro_id", "livroId", "id", "uuid"):
        val = item.get(key)
        if val is not None and str(val).strip():
            if key in ("id", "uuid") and isinstance(item.get("book"), dict):
                nested_book_id = extract_book_id(item["book"])
                if nested_book_id:
                    return nested_book_id
            return str(val).strip()
    return ""


def extract_rental_id(item: dict) -> str:
    for key in ("id", "rental_id", "rentalId"):
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def extract_title(item: dict, fallback_id: str) -> str:
    for key in ("title", "book_title", "bookTitle", "name", "titulo"):
        val = item.get(key)
        if val and str(val).strip():
            return str(val).strip()
    if isinstance(item.get("book"), dict):
        nested_title = extract_title(item["book"], "")
        if nested_title:
            return nested_title
    return f"Livro_{fallback_id}" if fallback_id else "Livro_MEC"


def _first_non_empty_str(sources: list[dict], keys: tuple[str, ...]) -> str:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k in keys:
            val = src.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list) and val:
                first = val[0]
                if isinstance(first, str) and first.strip():
                    return first.strip()
                if isinstance(first, dict):
                    nested = first.get("name") or first.get("title") or first.get("label")
                    if isinstance(nested, str) and nested.strip():
                        return nested.strip()
            if isinstance(val, dict):
                nested = val.get("name") or val.get("title") or val.get("label")
                if isinstance(nested, str) and nested.strip():
                    return nested.strip()
    return ""


def extract_metadata(rental: dict, manifest: dict) -> tuple[str, str, str]:
    meta_block = manifest.get("metadata") if isinstance(manifest.get("metadata"), dict) else {}
    book_block = rental.get("book") if isinstance(rental.get("book"), dict) else {}
    sources = [meta_block, manifest, book_block, rental]

    author = _first_non_empty_str(
        sources,
        ("author", "authors", "creator", "creators", "autor", "autores", "writer"),
    )
    publisher = _first_non_empty_str(
        sources,
        ("publisher", "publishers", "editora", "imprint", "editorial"),
    )
    raw_date = _first_non_empty_str(
        sources,
        (
            "published",
            "published_at",
            "publishedAt",
            "publication_year",
            "publicationYear",
            "year",
            "ano",
            "ano_publicacao",
            "release_year",
            "date",
            "issued",
        ),
    )

    year_match = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", raw_date)
    year = year_match.group(1) if year_match else raw_date
    return author, publisher, year


def _sanitize_filename_part(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", str(text or ""))
    cleaned = "".join(c for c in cleaned if c.isalnum() or c in (" ", "-", "_", ".", ","))
    return re.sub(r"\s+", " ", cleaned).strip(" .")


def build_epub_filename(title: str, author: str, book_id: str) -> str:
    safe_title = _sanitize_filename_part(title) or f"book_{book_id}"
    safe_author = _sanitize_filename_part(author)
    if safe_author:
        return f"{safe_title} - {safe_author}.epub"
    return f"{safe_title}.epub"


def extract_webpub_id(manifest: dict) -> str:
    links = manifest.get("links")
    if isinstance(links, list):
        for link in links:
            if not isinstance(link, dict):
                continue
            href = str(link.get("href") or "")
            match = re.search(r"/webpub/([^/]+)/manifest\.json", href)
            if match:
                return match.group(1).strip()
    return ""


def find_rental_candidates(payload: object) -> list[dict]:
    found: list[dict] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            for elem in node:
                walk(elem)
        elif isinstance(node, dict):
            has_book_ref = (
                any(k in node for k in ("book_id", "bookId", "livro_id", "livroId", "book", "title", "titulo"))
                or ("id" in node and any(k in node for k in ("status", "expires_at", "expiration_date", "due_date", "end_date", "rentalId", "rental_id", "userId", "user_id")))
            )
            if has_book_ref and extract_book_id(node):
                found.append(node)
            for val in node.values():
                if isinstance(val, (dict, list)):
                    walk(val)

    walk(payload)
    return found


def summarize_structure(payload: object, depth: int = 0) -> str:
    if depth > 4:
        return "..."
    if isinstance(payload, dict):
        keys = list(payload.keys())[:12]
        parts = [f"{k}: {summarize_structure(payload[k], depth + 1)}" for k in keys]
        return "{" + ", ".join(parts) + "}"
    if isinstance(payload, list):
        sample = summarize_structure(payload[0], depth + 1) if payload else "vazio"
        return f"list(len={len(payload)}, item0={sample})"
    return type(payload).__name__


def fetch_active_rental(base_url: str, token: str) -> dict | None:
    headers = build_headers(token, base_url)
    diagnostics = []

    for path in CANDIDATE_RENTAL_PATHS:
        url = urljoin(f"{base_url}/", path.lstrip("/"))
        try:
            resp = requests.get(url, headers=headers, timeout=25)
        except requests.RequestException as exc:
            diagnostics.append(f"{path} -> erro de rede: {exc}")
            continue

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                diagnostics.append(f"{path} -> 200 mas resposta não é JSON")
                continue

            print(f"Estrutura recebida de {path}: {summarize_structure(data)}")
            candidates = find_rental_candidates(data)
            active_candidates = [c for c in candidates if not is_explicitly_inactive(c)]

            if active_candidates:
                chosen = active_candidates[0]
                print(f"Empréstimo ativo encontrado via {path} (total de candidatos: {len(candidates)}).")
                return chosen

            diagnostics.append(f"{path} -> 200 (candidatos encontrados: {len(candidates)}, ativos: 0)")
        elif resp.status_code == 404:
            diagnostics.append(f"{path} -> 404")
        else:
            snippet = (resp.text or "").strip().replace("\n", " ")[:120]
            diagnostics.append(f"{path} -> HTTP {resp.status_code} ({snippet})")

    print("Diagnóstico das rotas testadas:")
    for line in diagnostics:
        print(f"  - {line}")
    return None


def fetch_manifest(base_url: str, token: str, book_id: str) -> dict:
    url = urljoin(f"{base_url}/", f"api/backend/books/{book_id}/manifest")
    resp = requests.get(url, headers=build_headers(token, base_url), timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and isinstance(data.get("manifest"), dict):
        return data["manifest"]
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        return data["data"]
    return data if isinstance(data, dict) else {}


def _extract_list_by_keys(manifest: dict, keys: tuple[str, ...]) -> list[dict]:
    for k in keys:
        val = manifest.get(k)
        if isinstance(val, list) and val:
            return [x for x in val if isinstance(x, dict)]
    return []


def download_resource(
    base_url: str,
    token: str,
    book_id: str,
    webpub_id: str,
    rental_id: str,
    raw_href: str,
    debug_first: bool = False,
) -> bytes:
    headers = build_headers(token, base_url)
    stripped = raw_href.strip()
    if stripped.startswith(("http://", "https://")):
        resp = requests.get(stripped, headers=headers, timeout=60)
        resp.raise_for_status()
        if resp.content:
            return resp.content
        raise RuntimeError(f"Capa/recurso vazio em {stripped}")

    no_lead = stripped.lstrip("/")
    no_oebps = no_lead[6:] if no_lead.lower().startswith("oebps/") else no_lead
    encoded_no_lead = quote(no_lead, safe="")

    urls_to_try: list[str] = []
    if webpub_id:
        urls_to_try.extend([
            f"{base_url}/epub-proxy/webpub/{webpub_id}/{no_lead}",
            f"{base_url}/epub-proxy/webpub/{webpub_id}/{no_oebps}",
        ])
    urls_to_try.extend([
        f"{base_url}/epub-proxy/webpub/{book_id}/{no_lead}",
        f"{base_url}/epub-proxy/webpub/{book_id}/{no_oebps}",
        f"{base_url}/api/backend/books/{book_id}/files/{encoded_no_lead}",
        f"{base_url}/api/backend/books/{book_id}/assets/{encoded_no_lead}",
    ])
    if rental_id:
        urls_to_try.append(f"{base_url}/api/backend/rentals/{rental_id}/resource?href={encoded_no_lead}")

    attempts_log = []
    for target_url in urls_to_try:
        try:
            resp = requests.get(target_url, headers=headers, timeout=60)
            body_txt = (resp.text or "").strip().replace("\n", " ")[:160]
            if resp.status_code == 200 and resp.content:
                return resp.content
            attempts_log.append(f"HTTP {resp.status_code} em {target_url} -> {body_txt}")
        except requests.RequestException as exc:
            attempts_log.append(f"ERR em {target_url} -> {exc}")

    if debug_first:
        print("Detalhes das tentativas de download do primeiro recurso:")
        for line in attempts_log:
            print(f"  * {line}")

    raise RuntimeError(f"Falha ao baixar '{raw_href}': {attempts_log[-1] if attempts_log else 'sem resposta'}")


def fetch_cover_bytes(
    base_url: str,
    token: str,
    book_id: str,
    webpub_id: str,
    rental_id: str,
    rental: dict,
    manifest: dict,
    resources: list[dict],
    files_in_oebps: dict[str, bytes],
) -> tuple[bytes | None, str | None]:
    for container in (resources, manifest.get("links") if isinstance(manifest.get("links"), list) else []):
        for item in container:
            if not isinstance(item, dict):
                continue
            rel = item.get("rel")
            rels = rel if isinstance(rel, list) else [rel]
            rels_low = {str(r).lower() for r in rels if r}
            if "cover" in rels_low or "cover-image" in rels_low:
                href = str(item.get("href") or item.get("url") or "").strip()
                mime = str(item.get("type") or item.get("mediaType") or "").strip() or None
                if href:
                    clean_href = href.lstrip("/")
                    if clean_href in files_in_oebps:
                        return files_in_oebps[clean_href], mime
                    try:
                        return download_resource(base_url, token, book_id, webpub_id, rental_id, href), mime
                    except Exception as exc:
                        print(f"Aviso: falha ao baixar capa via manifesto ({href}): {exc}")

    book_block = rental.get("book") if isinstance(rental.get("book"), dict) else {}
    for src in (rental, book_block, manifest):
        if not isinstance(src, dict):
            continue
        for key in ("cover_url", "coverUrl", "cover", "thumbnail", "thumbnail_url", "image", "imagem_capa", "capa"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    return download_resource(base_url, token, book_id, webpub_id, rental_id, val.strip()), None
                except Exception as exc:
                    print(f"Aviso: falha ao baixar capa via campo '{key}': {exc}")

    for href, blob in files_in_oebps.items():
        if href.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            return blob, None

    return None, None


def main() -> None:
    base_url = resolve_base_url()
    token = (os.environ.get("MEC_AUTH_TOKEN") or "").strip()
    books_folder_id = os.environ["GDRIVE_BOOKS_FOLDER_ID"].strip()
    forced_book_id = (os.environ.get("MEC_BOOK_ID") or "").strip()

    if not token:
        raise RuntimeError("MEC_AUTH_TOKEN está vazio.")

    drive_service = get_drive_service()

    if forced_book_id:
        rental = {"book_id": forced_book_id, "title": f"Livro_{forced_book_id}"}
    else:
        rental = fetch_active_rental(base_url, token)

    if not rental:
        print("Sem empréstimo ativo/válido detectado. Nenhum livro novo salvo na pasta 'Livros'.")
        return

    book_id = extract_book_id(rental)
    rental_id = extract_rental_id(rental)
    title = extract_title(rental, book_id)

    if not book_id:
        raise RuntimeError("Não foi possível identificar o ID do livro no empréstimo ativo.")

    if book_exists_in_folder(drive_service, books_folder_id, book_id):
        print(f"Livro '{title}' (book_id={book_id}) já está salvo na pasta 'Livros'. Nada novo a baixar.")
        return

    print(f"Gerando EPUB para empréstimo ativo: {title} (book_id={book_id})")
    manifest = fetch_manifest(base_url, token, book_id)
    webpub_id = extract_webpub_id(manifest)
    author, publisher, published_year = extract_metadata(rental, manifest)
    print(f"Metadados: autor='{author}', editora='{publisher}', ano='{published_year}'")
    print(f"Estrutura do manifesto: {summarize_structure(manifest)}")
    print(f"WebPub ID extraído: {webpub_id or '(não encontrado)'}")

    reading_order = _extract_list_by_keys(manifest, ("readingOrder", "reading_order", "spine", "chapters", "items"))
    resources = _extract_list_by_keys(manifest, ("resources", "assets", "links"))
    toc = _extract_list_by_keys(manifest, ("toc", "tableOfContents", "table_of_contents", "nav"))

    if reading_order:
        print(f"Primeiro item de readingOrder: {reading_order[0]}")

    files_in_oebps: dict[str, bytes] = {}
    spine_items = []
    resource_items = []

    for idx, item in enumerate(reading_order):
        href = str(item.get("href") or item.get("url") or item.get("src") or "").strip()
        media_type = str(item.get("type") or item.get("mediaType") or "application/xhtml+xml").strip()
        if not href:
            continue
        clean_href = href.lstrip("/")
        blob = download_resource(base_url, token, book_id, webpub_id, rental_id, href, debug_first=(idx == 0))
        files_in_oebps[clean_href] = blob
        spine_items.append((f"spine_{idx}", clean_href, media_type))

    for idx, res in enumerate(resources):
        href = str(res.get("href") or res.get("url") or res.get("src") or "").strip()
        media_type = str(res.get("type") or res.get("mediaType") or "application/octet-stream").strip()
        if not href:
            continue
        clean_href = href.lstrip("/")
        if clean_href not in files_in_oebps:
            files_in_oebps[clean_href] = download_resource(
                base_url, token, book_id, webpub_id, rental_id, href, debug_first=False
            )
        resource_items.append((f"res_{idx}", clean_href, media_type))

    cover_bytes, cover_mime = fetch_cover_bytes(
        base_url,
        token,
        book_id,
        webpub_id,
        rental_id,
        rental,
        manifest,
        resources,
        files_in_oebps,
    )
    print(f"Capa encontrada: {'sim (' + str(len(cover_bytes)) + ' bytes)' if cover_bytes else 'não'}")

    toc_entries = [
        (
            str(entry.get("title") or entry.get("label") or f"Capítulo {i + 1}"),
            str(entry.get("href") or entry.get("url") or "").lstrip("/"),
        )
        for i, entry in enumerate(toc)
        if (entry.get("href") or entry.get("url"))
    ]
    if not toc_entries:
        toc_entries = [(f"Parte {i + 1}", href) for i, (_, href, _) in enumerate(spine_items)]

    print(f"Resumo do manifesto: spine={len(spine_items)}, resources={len(resource_items)}, toc={len(toc_entries)}")
    if spine_items:
        first_blob = files_in_oebps.get(spine_items[0][1], b"")
        print(f"Primeiro capítulo ({spine_items[0][1]}): {len(first_blob)} bytes")

    epub_filename = build_epub_filename(title, author, book_id)
    epub_path = Path("build") / epub_filename
    write_epub(
        epub_path,
        title,
        files_in_oebps,
        spine_items,
        resource_items,
        toc_entries,
        author=author,
        publisher=publisher,
        published_year=published_year,
        cover_bytes=cover_bytes,
        cover_mime=cover_mime,
    )

    file_id = upload_epub_to_folder(drive_service, epub_path, books_folder_id, book_id)
    print(f"EPUB '{epub_filename}' salvo diretamente na pasta 'Livros' (file_id={file_id}).")


if __name__ == "__main__":
    main()
