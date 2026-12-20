# TvC MongoDB Cloud Vault API (1-Click Vercel Deploy)

Serverless FastAPI + MongoDB Atlas bridge so **Android** and **Desktop** stay 100% in sync without ever putting `MONGODB_URI` inside the Android APK.

## Deploy in 3 Clicks (Browser Only — No CLI Needed)
1. Go to https://vercel.com/new and import your **`TvC`** GitHub repository.
2. Under **Root Directory**, click **Edit** and select **`vercel_api`**.
3. Under **Environment Variables**, add:
   - `MONGODB_KEY` = *(from your local `.env`)*
   - `MONGODB_URI_ENC` = *(from your local `.env`)*
   - `VAULT_SYNC_TOKEN` = *(any long random secret token)*
4. Click **Deploy**!
   - Open `https://<your-project>.vercel.app/health` — it should return `{"ok": true, "db": "connected"}`.

## Connect Desktop & Android
- **Desktop (`.env` in project root):**
  ```env
  CLOUD_VAULT_URL=https://<your-project>.vercel.app
  VAULT_SYNC_TOKEN=<same-token>
  VAULT_PASSPHRASE=<your-encryption-passphrase>
  ```
- **Android App:** Tap the version badge → **MongoDB Cloud Vault (E2E)**, enter the same Vercel URL, Sync Token, and Vault Passphrase, and tap **Save & Sync Now**.
