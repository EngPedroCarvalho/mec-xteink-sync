name: Sync MEC Livros to Google Drive

on:
  repository_dispatch:
    types: [sync-mec-rental]
  workflow_dispatch: {}

jobs:
  sync:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: "pip"

      - name: Install dependencies
        run: pip install -r requirements.txt

      - name: Run sync script
        env:
          MEC_BASE_URL: ${{ secrets.MEC_BASE_URL }}
          MEC_AUTH_TOKEN: ${{ secrets.MEC_AUTH_TOKEN }}
          GDRIVE_CLIENT_ID: ${{ secrets.GDRIVE_CLIENT_ID }}
          GDRIVE_CLIENT_SECRET: ${{ secrets.GDRIVE_CLIENT_SECRET }}
          GDRIVE_REFRESH_TOKEN: ${{ secrets.GDRIVE_REFRESH_TOKEN }}
          GDRIVE_SERVICE_ACCOUNT_JSON: ${{ secrets.GDRIVE_SERVICE_ACCOUNT_JSON }}
          GDRIVE_BOOKS_FOLDER_ID: ${{ secrets.GDRIVE_BOOKS_FOLDER_ID }}
        run: python scripts/sync_mec_to_drive.py
