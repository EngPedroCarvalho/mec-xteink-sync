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


def book_exists_in_folder(service, folder_id: str, book_id: str) -> bool:
    """
    Verifica se o livro (pelo appProperties mec_book_id) já está salvo na pasta Livros.
    """
    query = (
        f"'{folder_id}' in parents and "
        "mimeType = 'application/epub+zip' and trashed = false"
    )
    page_token = None
    while True:
        results = service.files().list(
            q=query,
            fields="nextPageToken, files(id, name, appProperties)",
            pageSize=100,
            pageToken=page_token,
        ).execute()
        for item in results.get("files", []):
            props = item.get("appProperties") or {}
            if props.get("mec_book_id") == str(book_id):
                return True
        page_token = results.get("nextPageToken")
        if not page_token:
            break
    return False


def upload_epub_to_folder(
    service,
    epub_path: Path,
    folder_id: str,
    book_id: str,
) -> str:
    metadata = {
        "name": epub_path.name,
        "parents": [folder_id],
        "mimeType": "application/epub+zip",
        "appProperties": {"mec_book_id": str(book_id)},
    }
    media = MediaFileUpload(str(epub_path), mimetype="application/epub+zip", resumable=True)
    created = service.files().create(body=metadata, media_body=media, fields="id, name").execute()
    return created["id"]
