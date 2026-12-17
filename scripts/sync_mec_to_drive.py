from datetime import datetime, timezone
import os
from pathlib import Path
import re
from urllib.parse import urljoin
import requests
from epub_builder import write_epub
from drive_manager import (
    get_drive_service,
    move_epubs_to_books_folder,
    upload_epub_to_mec_folder,
)

CANDIDATE_RENTAL_PATHS = [
    "/api/backend/rentals/active",
    "/api/backend/rentals/current",
    "/api/backend/rentals",
    "/api/backend/loans/active",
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
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{base_url}/",
    }


def resolve_base_url() -> str:
    raw = (os.environ.get("MEC_BASE_URL") or "").strip()
    match = re.search(r"(?:https?://)?([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})", raw)
    if match:
        host = match.group(1).strip(".")
        return f"https://{host}"
    return "https://meclivros.mec.gov.br"


def is_rental_expired(rental: dict) -> bool:
    for field in ("expires_at", "expiration_date", "due_date", "end_date", "expiresAt", "dueDate"):
        raw_val = rental.get(field)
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

    if rental.get("is_expired") is True or str(rental.get("status", "")).lower() in (
        "expired",
        "returned",
        "finished",
        "expirado",
        "devolvido",
    ):
        return True

    return False


def extract_rental_item(payload: object) -> dict | None:
    if isinstance(payload, dict):
        # Caso venha aninhado em chaves comuns
        for key in ("rental", "activeRental", "active_rental", "loan", "data", "item", "book"):
            nested = payload.get(key)
            if isinstance(nested, dict) and (
                nested.get("book_id") or nested.get("bookId") or nested.get("id") or nested.get("title")
            ):
                return nested
            if isinstance(nested, list) and nested:
                first = extract_rental_item(nested[0])
                if first:
                    return first

        if payload.get("book_id") or payload.get("bookId") or payload.get("id") or payload.get("title"):
            return payload

    elif isinstance(payload, list) and payload:
        for item in payload:
            if isinstance(item, dict) and not is_rental_expired(item):
                return extract_rental_item(item) or item
        if isinstance(payload[0], dict):
            return extract_rental_item(payload[0]) or payload[0]

    return None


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

            item = extract_rental_item(data)
            if item and not is_rental_expired(item):
                print(f"Empréstimo encontrado via rota: {path}")
                return item
            diagnostics.append(f"{path} -> 200 sem empréstimo ativo/válido")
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
    return resp.json()


def download_resource(base_url: str, token: str, book_id: str, href: str) -> bytes:
    proxy_base = urljoin(f"{base_url}/", f"epub-proxy/webpub/{book_id}/")
    target_url = urljoin(proxy_base, href.lstrip("/"))
    resp = requests.get(target_url, headers=build_headers(token, base_url), timeout=60)
    resp.raise_for_status()
    return resp.content


def main() -> None:
    base_url = resolve_base_url()
    token = (os.environ.get("MEC_AUTH_TOKEN") or "").strip()
    mec_folder_id = os.environ["GDRIVE_MEC_FOLDER_ID"].strip()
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
        moved = move_epubs_to_books_folder(drive_service, mec_folder_id, books_folder_id, keep_book_id=None)
        print(f"Sem empréstimo ativo/válido detectado. Arquivos movidos de 'MEC Livros' para 'Livros': {moved}")
        return

    book_id = str(
        rental.get("book_id")
        or rental.get("bookId")
        or rental.get("id")
        or ""
    ).strip()
    title = str(rental.get("title") or rental.get("name") or f"Livro_{book_id}").strip()

    if not book_id:
        raise RuntimeError("Não foi possível identificar o ID do livro no empréstimo ativo.")

    moved = move_epubs_to_books_folder(drive_service, mec_folder_id, books_folder_id, keep_book_id=book_id)
    if moved:
        print(f"Livros anteriores movidos de 'MEC Livros' para 'Livros': {moved}")

    existing = drive_service.files().list(
        q=f"'{mec_folder_id}' in parents and mimeType = 'application/epub+zip' and trashed = false",
        fields="files(id, name, appProperties)",
    ).execute()
    for item in existing.get("files", []):
        props = item.get("appProperties") or {}
        if props.get("mec_book_id") == book_id:
            print(f"Livro '{title}' (book_id={book_id}) já está em 'MEC Livros'. Nada novo a baixar.")
            return

    print(f"Gerando EPUB para empréstimo ativo: {title} (book_id={book_id})")
    manifest = fetch_manifest(base_url, token, book_id)

    reading_order = manifest.get("readingOrder", [])
    resources = manifest.get("resources", [])
    toc = manifest.get("toc", [])

    files_in_oebps: dict[str, bytes] = {}
    spine_items = []
    resource_items = []

    for idx, item in enumerate(reading_order):
        href = item.get("href", "")
        media_type = item.get("type", "application/xhtml+xml")
        if not href:
            continue
        clean_href = href.lstrip("/")
        files_in_oebps[clean_href] = download_resource(base_url, token, book_id, clean_href)
        spine_items.append((f"spine_{idx}", clean_href, media_type))

    for idx, res in enumerate(resources):
        href = res.get("href", "")
        media_type = res.get("type", "application/octet-stream")
        if not href:
            continue
        clean_href = href.lstrip("/")
        if clean_href not in files_in_oebps:
            files_in_oebps[clean_href] = download_resource(base_url, token, book_id, clean_href)
        resource_items.append((f"res_{idx}", clean_href, media_type))

    toc_entries = [
        (entry.get("title", f"Capítulo {i + 1}"), entry.get("href", "").lstrip("/"))
        for i, entry in enumerate(toc)
        if entry.get("href")
    ]
    if not toc_entries:
        toc_entries = [(f"Parte {i + 1}", href) for i, (_, href, _) in enumerate(spine_items)]

    safe_filename = "".join(c for c in title if c.isalnum() or c in (" ", "-", "_")).strip() or f"book_{book_id}"
    epub_path = Path("build") / f"{safe_filename}.epub"
    write_epub(epub_path, title, files_in_oebps, spine_items, resource_items, toc_entries)

    file_id = upload_epub_to_mec_folder(drive_service, epub_path, mec_folder_id, book_id)
    print(f"EPUB salvo em 'MEC Livros' (file_id={file_id}).")


if __name__ == "__main__":
    main()
