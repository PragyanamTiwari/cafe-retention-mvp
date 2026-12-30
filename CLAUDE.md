# CLAUDE.md

Minimal multi-cafe MVP: QR-powered customer retention and WhatsApp automation.

## Tech Stack
- Python, FastAPI
- SQLite via the `sqlite3` standard library
- Jinja2 templates, Tailwind CSS (CDN)
- `qrcode[pil]`, `httpx`, `python-dotenv`

## Environment
- Windows PowerShell
- Local virtual environment in `.venv`, packages installed with `pip` (do not use `uv`)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Scope Rules
- Phase 1, plus Phase 2: reviews (bill link `/review/{token}`, counter QR `/{cafe_slug}/review`) and the owner dashboard (protected by `ADMIN_API_KEY`).
- Do NOT add NFC cards, billing, or user accounts.
- The app serves multiple cafes, so keep each cafe's data separate.

## Code Style
- Simple, clean, and well-commented.
- No over-engineering.
