# 📷 Vetto

**Vetto** is a lightweight CLI tool that verifies whether media files in a local folder have been backed up to your Google Photos account.

It attaches to an existing Chrome browser session via the Chrome DevTools Protocol (CDP), searches Google Photos for each filename, and blocks image/video downloads to keep bandwidth usage low.

---

## Why Vetto Exists (The `VeritoGP` Story)

Vetto is the successor to [VeritoGP](https://github.com/asolidum/VeritoGP), a Java tool that compared a local directory listing against Google Photos using the [Google Photos API](https://developers.google.com/photos).

In March 2025, Google removed the `photoslibrary.readonly` OAuth scope from the Google Photos Library API. Under the restricted scope:
* Apps can generally only read items **they uploaded themselves** (`photoslibrary.readonly.appcreateddata`).
* Reading items backed up natively from a phone requires manual selection via the [**Picker API**](https://developers.google.com/photos/picker/reference/rest).

Because changing phone upload workflows, mirroring libraries to another cloud, or periodically downloading full Google Takeout archives were either too heavy on bandwidth or lacked automation, **Vetto** preserves a simple validation check using your existing authenticated browser session.

---

## How It Works

1. [Start a Chrome instance](#starting-chrome-instance) with remote debugging enabled (`127.0.0.1:9222`) and sign in to Google Photos once.
2. Vetto connects to that running browser via Playwright (`connect_over_cdp`).
3. For each media file in your target folder, Vetto opens `https://photos.google.com/search/<filename>` in a temporary tab.
4. Route interception aborts image/video CDN requests (such as `lh3.googleusercontent.com`) so only lightweight page metadata loads.
5. Vetto checks for results vs. an empty/no-results state, waits a short jittered delay (1–2s) to reduce rate-limiting risk, and prints a summary of missing files.

---

## Usage

Make sure you have [started a Chrome instance (see below)](#starting-chrome-instance).

```bash
python vetto.py /path/to/your/photos
```

---

### Starting Chrome Instance

Launch a dedicated Chrome instance with remote debugging bound to loopback (`127.0.0.1:9222`). Using a separate profile directory is required on recent Chrome builds and avoids locking your everyday profile.

#### macOS
```bash
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
  --remote-debugging-port=9222 \
  --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$HOME/chrome-cdp-profile" \
  --no-first-run
```

#### Linux
```bash
google-chrome \
  --remote-debugging-port=9222 \
  --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$HOME/chrome-cdp-profile" \
  --no-first-run
```

#### Windows (PowerShell)
```bash
& "C:\Program Files\Google\Chrome\Application\chrome.exe" `
  --remote-debugging-port=9222 `
  --remote-debugging-address=127.0.0.1 `
  --user-data-dir="$HOME\chrome-cdp-profile" `
  --no-first-run
```

### Verifying

In a second terminal, run `curl http://127.0.0.1:9222/json/version`
(Or open [http://127.0.0.1:9222/json/version](http://127.0.0.1:9222/json/version) in another browser tab.) You should see JSON containing your Chrome version and a `webSocketDebuggerUrl` field rather than a connection error.

---

## Prerequisites

* **Python 3.10+**
* **Google Chrome**
* **Playwright for Python (no browser binary download is required when attaching over CDP):**
  ```bash
  pip install playwright
  ```

## Notes

* **Filename collisions**: Generic names (like `IMG_0001.JPG`) can match older files or produce false positives.
* **UI drift & locale**: Empty-state text and DOM selectors can change across Google Photos updates.
* **Local security**: Keep port `9222` bound to `127.0.0.1` so other machines on your network cannot control the session.
