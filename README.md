# Face Verify Portal (Flask + MongoDB + InsightFace)

Login (`Admin` / `admin@1234`), capture **Left/Right/Front** from webcam, verify against MongoDB, bulk import via Excel+Photos zip.

## Run
```
cd backend
python -m venv .venv
# Windows PowerShell:
. .venv/Scripts/Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

pip install -U pip
pip install -r requirements.txt

# edit .env for your Mongo URI / threshold if needed
python app.py
```
Open http://127.0.0.1:8000

## Bulk Upload Zip
- Include an Excel with columns: `Name, Company Name, Purpose of Visit, Contact, Address, Email, Photo`
- Include a folder of photos; the `Photo` cell should reference the photo filename (or a relative path inside the zip).
- The server computes embeddings and upserts people.

## Verification Log
Successful verifications are recorded in `verifications` with person_id, verification_type, captured snapshot paths, IST timestamp, and similarity.
