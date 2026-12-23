# Freelance Notification Watcher

Lightweight Python 3.12 notification watcher for Kwork and FL.ru built with **zero external dependencies** (standard library only). Designed to eliminate idle LLM token burn while waiting for client replies or new orders.

## Modes

1. **`--mode cdp` (Chrome DevTools Protocol):**
   - Connects to a local Google Chrome `DevToolsActivePort` (enabled via `chrome://inspect/#remote-debugging`, compatible with Chrome 136+ Browser WebSocket endpoints).
   - Uses a minimal built-in RFC 6455 loopback WebSocket client (`LocalWebSocket` + `BrowserCdpClient`).
   - Polls unread inbox and order badge counts on open Kwork & FL.ru tabs with read-only DOM queries.
2. **`--mode imap` (Email Notifications):**
   - Connects via IMAP SSL (port 993, read-only `INBOX` inspection using `BODY.PEEK`).
   - Watches for new unseen notification emails from `kwork.ru` or `fl.ru`.

The watcher exits with code `0` and prints a single JSON event **only** when a new message or order is detected.

## Requirements

- Python 3.10+ (stdlib only, no `pip install` needed).

## Usage

### CDP Mode

```bash
python watcher.py --mode cdp --interval 120
```

### IMAP Mode

Set the app password via environment variable `WATCHER_IMAP_PASS`:

```bash
export WATCHER_IMAP_HOST=imap.example.com
export WATCHER_IMAP_USER=you@example.com
export WATCHER_IMAP_PASS=your-app-password
python watcher.py --mode imap --interval 120
```

On Windows PowerShell:

```powershell
$env:WATCHER_IMAP_PASS = "your-app-password"
python watcher.py --mode imap --imap-host imap.example.com --imap-user you@example.com --interval 120
```

## Tests

```bash
python -m unittest discover -v
```
