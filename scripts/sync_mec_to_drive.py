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


def download_resource(base_url: str, token: str, book_id: str, raw_href: str) -> bytes:
    headers = build_headers(token, base_url)
    stripped = raw_href.strip()
    no_lead = stripped.lstrip("/")
    no_oebps = no_lead[6:] if no_lead.lower().startswith("oebps/") else no_lead

    urls_to_try = [
        urljoin(f"{base_url}/epub-proxy/webpub/{book_id}/", no_oebps),
        urljoin(f"{base_url}/epub-proxy/webpub/{book_id}/", no_lead),
        urljoin(f"{base_url}/", no_lead),
        urljoin(f"{base_url}/", f"api/backend/books/{book_id}/resource?href={no_lead}"),
    ]

    last_resp: requests.Response | None = None
    last_exc: Exception | None = None

    for target_url in urls_to_try:
        try:
            resp = requests.get(target_url, headers=headers, timeout=60)
            if resp.status_code == 200 and resp.content:
                return resp.content
            last_resp = resp
        except requests.RequestException as exc:
            last_exc = exc

    if last_resp is not None:
        body_preview = (last_resp.text or "").strip().replace("\n", " ")[:200]
        raise RuntimeError(
            f"Falha ao baixar '{raw_href}' (último status HTTP {last_resp.status_code} em {last_resp.url}): {body_preview}"
        )
    if last_exc:
        raise last_exc
    raise RuntimeError(f"Falha ao baixar recurso: {raw_href}")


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

    book_id = extract_book_id(rental)
    title = extract_title(rental, book_id)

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
    print(f"Estrutura do manifesto: {summarize_structure(manifest)}")

    reading_order = _extract_list_by_keys(manifest, ("readingOrder", "reading_order", "spine", "chapters", "items"))
    resources = _extract_list_by_keys(manifest, ("resources", "assets", "links"))
    toc = _extract_list_by_keys(manifest, ("toc", "tableOfContents", "table_of_contents", "nav"))

    if reading_order:
        print(f"Primeiro item de readingOrder: {reading_order[0]}")
    if isinstance(manifest.get("links"), list):
        print(f"Links do manifesto: {manifest['links']}")

    files_in_oebps: dict[str, bytes] = {}
    spine_items = []
    resource_items = []

    for idx, item in enumerate(reading_order):
        href = str(item.get("href") or item.get("url") or item.get("src") or "").strip()
        media_type = str(item.get("type") or item.get("mediaType") or "application/xhtml+xml").strip()
        if not href:
            continue
        clean_href = href.lstrip("/")
        blob = download_resource(base_url, token, book_id, href)
        files_in_oebps[clean_href] = blob
        spine_items.append((f"spine_{idx}", clean_href, media_type))

    for idx, res in enumerate(resources):
        href = str(res.get("href") or res.get("url") or res.get("src") or "").strip()
        media_type = str(res.get("type") or res.get("mediaType") or "application/octet-stream").strip()
        if not href:
            continue
        clean_href = href.lstrip("/")
        if clean_href not in files_in_oebps:
            files_in_oebps[clean_href] = download_resource(base_url, token, book_id, href)
        resource_items.append((f"res_{idx}", clean_href, media_type))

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

    safe_filename = "".join(c for c in title if c.isalnum() or c in (" ", "-", "_")).strip() or f"book_{book_id}"
    epub_path = Path("build") / f"{safe_filename}.epub"
    write_epub(epub_path, title, files_in_oebps, spine_items, resource_items, toc_entries)

    file_id = upload_epub_to_mec_folder(drive_service, epub_path, mec_folder_id, book_id)
    print(f"EPUB salvo em 'MEC Livros' (file_id={file_id}).")


if __name__ == "__main__":
    main()
