import json
import os
from pathlib import Path
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/drive"]


def get_drive_service():
    client_id = (os.environ.get("GDRIVE_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("GDRIVE_CLIENT_SECRET") or "").strip()
    refresh_token = (os.environ.get("GDRIVE_REFRESH_TOKEN") or "").strip()

    missing_oauth = [
        name
        for name, val in (
            ("GDRIVE_CLIENT_ID", client_id),
            ("GDRIVE_CLIENT_SECRET", client_secret),
            ("GDRIVE_REFRESH_TOKEN", refresh_token),
        )
        if not val
    ]

    if not missing_oauth:
        print("Autenticando no Google Drive via OAuth de usuário (refresh_token).")
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=SCOPES,
        )
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    print(f"Aviso: variáveis OAuth ausentes/vazias ({', '.join(missing_oauth)}). Tentando Service Account.")
    raw_json = (os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON") or "").strip()
    if not raw_json:
        raise RuntimeError(
            "Configure GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET e GDRIVE_REFRESH_TOKEN "
            "(ou GDRIVE_SERVICE_ACCOUNT_JSON)."
        )
    info = json.loads(raw_json)
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def move_epubs_to_books_folder(
    service,
    mec_folder_id: str,
    books_folder_id: str,
    keep_book_id: str | None = None,
) -> list[str]:
    """
    Move arquivos .epub da pasta 'MEC Livros' para a pasta 'Livros'.
    Se keep_book_id for informado, mantém apenas o arquivo daquele livro ativo
    e move os demais (ex.: empréstimos encerrados ou anteriores).
    Se keep_book_id for None (ex.: prazo encerrado / sem empréstimo ativo),
    move todos os .epub de 'MEC Livros' para 'Livros'.
    """
    query = (
        f"'{mec_folder_id}' in parents and "
        "mimeType = 'application/epub+zip' and trashed = false"
    )
    results = service.files().list(
        q=query,
        fields="files(id, name, parents, appProperties)",
    ).execute()

    moved_names = []
    for item in results.get("files", []):
        props = item.get("appProperties") or {}
        file_book_id = props.get("mec_book_id")
        if keep_book_id and file_book_id == keep_book_id:
            continue

        file_id = item["id"]
        previous_parents = ",".join(item.get("parents", []))
        service.files().update(
            fileId=file_id,
            addParents=books_folder_id,
            removeParents=previous_parents,
            fields="id, parents",
        ).execute()
        moved_names.append(item["name"])

    return moved_names


def upload_epub_to_mec_folder(
    service,
    epub_path: Path,
    mec_folder_id: str,
    book_id: str,
) -> str:
    metadata = {
        "name": epub_path.name,
        "parents": [mec_folder_id],
        "mimeType": "application/epub+zip",
        "appProperties": {"mec_book_id": str(book_id)},
    }
    media = MediaFileUpload(str(epub_path), mimetype="application/epub+zip", resumable=True)
    created = service.files().create(body=metadata, media_body=media, fields="id, name").execute()
    return created["id"]
