---
name: google-drive-sync
description: Sync local directories and files to Google Drive with automatic timestamp versioning for duplicate files. Use this skill when the user wants to batch upload/sync a local folder to Google Drive without causing ambiguously named duplicates or overwriting them.
---

# Google Drive Sync Skill

This skill provides a robust Python script to synchronize a local directory containing multiple folders and files to a specified Google Drive destination folder. 

## Capabilities
- **Hierarchical Sync**: Traverses local directories recursively, creating mirroring folders in Google Drive.
- **Timestamp Versioning**: If a file with the same name already exists in the target Google Drive folder, the newly uploaded file has a `_vYYYYMMDD_HHMMSS` timestamp appended to its name automatically (e.g. `report.pdf` becomes `report_v20260323_105500.pdf`), guaranteeing no overwrite conflicts.

## Setup and Usage

Before running the skill, the user must provide a Google Cloud Console Desktop application OAuth 2.0 `credentials.json` file. Place it in `.\credentials.json`. 

### Installation
Ensure the required libraries are installed in your environment:
```powershell
pip install -r .\requirements.txt
```

### Initial Run (Authentication)
The first time the script is executed, it will open the default browser to complete the Google OAuth flow. A `token.json` file will be generated locally so future runs execute headlessly in the background.

```powershell
python .\scripts\sync.py --local-dir "D:\path\to\your\folder" --remote-id "<YOUR_GDRIVE_FOLDER_ID>" --credentials ".\credentials.json" --token ".\token.json"
```

### Parameters
* `--local-dir`: The local directory whose contents you want to upload.
* `--remote-id`: The target Google Drive parent folder ID (can be extracted from the Google Drive web URL: `https://drive.google.com/drive/folders/<FOLDER_ID>`).
* `--credentials`: (Optional) Path to `credentials.json`. Defaults to `credentials.json` in the working directory.
* `--token`: (Optional) Path to save/load the OAuth `token.json`. Defaults to `token.json` in the working directory.
