# LAN HTTPS Setup Guide (Caddy + Waitress)

All future updates, bug fixes, migrations, GitHub pushes, and `deploy_to_lan.sh` syncs continue to work **identically** to your previous HTTP workflow.

## Architecture on `192.168.5.99`

```
Clinic Browsers  ──▶  HTTPS (192.168.5.99:8002, Caddy TLS)
                           │
                           ▼  HTTP (127.0.0.1:18002, X-Forwarded-Proto: https)
                      Waitress + Django (USE_SQLITE=True, DJANGO_HTTPS=True)
```

- **Local Mac development stays HTTP (`http://127.0.0.1:8000`):** `DJANGO_HTTPS` defaults to `False` locally, so `python manage.py runserver` works unchanged.
- **Sibling apps on `192.168.5.99` stay unaffected:** HSTS is disabled by default so HTTP services on other ports (such as Pead MDT) continue to work normally.

## First-Time Switch to HTTPS on `192.168.5.99`

1. Stop the old HTTP `start_lan_server.bat` window on `192.168.5.99`.
2. Sync the updated code using `deploy_to_lan.sh` when `smb://192.168.5.99/Databases` is mounted.
3. Double-click **`start_lan_https.bat`** on `192.168.5.99`.
   - On first run, it generates a private `.env` (with a random `DJANGO_SECRET_KEY`), runs `migrate` & `collectstatic`, downloads `caddy\caddy.exe` (if not already present), starts Waitress on `127.0.0.1:18002`, and launches Caddy on **`https://192.168.5.99:8002`**.
4. Open **`https://192.168.5.99:8002`** in clinic browsers (remember to update bookmarks from `http://` to `https://`).

## Optional: Remove Browser "Not Secure" Warning on Client PCs/Macs

Because `192.168.5.99` is a private LAN IP, Caddy generates an internal root CA certificate at:
`%AppData%\Caddy\pki\authorities\local\root.crt` (on Windows `192.168.5.99`).

- **Without installing `root.crt`:** Click **Advanced -> Proceed to 192.168.5.99** once per browser (traffic is still encrypted).
- **With installing `root.crt` once per workstation (recommended):**
  - Copy `root.crt` to each client machine:
    - **Windows:** Double-click `root.crt` -> **Install Certificate** -> **Local Machine** -> **Trusted Root Certification Authorities**.
    - **macOS:** Double-click `root.crt` -> add to **System** keychain -> open in Keychain Access -> set **Trust -> Always Trust**.
  - Every browser on that workstation will show a clean HTTPS padlock with no warnings.

## Ongoing Updates (Unchanged Workflow)

1. Test locally on `http://127.0.0.1:8000` -> commit & push to GitHub.
2. Run `./deploy_to_lan.sh` (preserves server `db.sqlite3`, `.env`, `caddy\caddy.exe`, `media/`, `backups/`).
3. On `192.168.5.99`, close the Waitress + Caddy console windows and re-run **`start_lan_https.bat`**.
