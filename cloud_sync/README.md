# TvC Zero-Knowledge Cloud Vault Sync (Fly.io)

Minimal FastAPI + MongoDB Atlas sync service that bridges your **Android APK** and **Desktop PC**.
Stores **only** client-side AES-256-GCM encrypted ciphertext (`TVC_E2E_V1:`), with per-check PDF snapshots stored in a separate collection (`encrypted_snapshots`) to stay well below MongoDB's 16 MB document limit.

## Deploy in 4 Commands (Windows PowerShell)

1. **Install Fly CLI & Log In:**
   ```powershell
   powershell -Command "iwr https://fly.io/install.ps1 -useb | iex"
   fly auth login
   ```
2. **Create Your Fly App** (pick a unique name if `tvc-vault-sync` is taken):
   ```powershell
   cd cloud_sync
   fly launch --no-deploy --copy-config
   ```
3. **Set Secrets** (never committed to Git):
   ```powershell
   # Generate a strong random token:
   python -c "import secrets; print(secrets.token_urlsafe(48))"

   fly secrets set MONGODB_URI="mongodb+srv://<user>:<pass>@<cluster>.mongodb.net/?retryWrites=true&w=majority"
   fly secrets set VAULT_SYNC_TOKEN="<paste-generated-token>"
   ```
4. **Deploy:**
   ```powershell
   fly deploy
   ```
   Verify `https://<your-app>.fly.dev/health` returns `{"ok": true, "db": "connected"}`.

## Connect Android & Desktop
- **Desktop (`.env` in project root):**
  ```env
  CLOUD_VAULT_URL=https://<your-app>.fly.dev
  VAULT_SYNC_TOKEN=<same-token>
  VAULT_PASSPHRASE=<your-encryption-passphrase>
  ```
- **Android App:** Open **Updates & Settings** → **Cloud Vault Sync (Fly.io)**, enter the same Sync URL, Sync Token, and Vault Passphrase, and tap **Save & Sync Now**.
