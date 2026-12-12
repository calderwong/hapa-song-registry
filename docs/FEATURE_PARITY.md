# Song Registry interfaces

The [Electron UI](../src/index.html) and [optional loopback API](../src/api-server.js) read local registry data. Keep the listener local. Health can reveal a filesystem path and song reads can expose private metadata. Keep raw responses, media and credentials out of published evidence. The [registry checker](../scripts/verify_registry.py) compares JSON and SQLite data. It cannot establish successful playback or rights to share a recording.

| Capability | API | CLI | UI | Data source | Auth | Verification | Status |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Check the registry | `GET /api/health` | `npm run check` validates generated files | Library | Registry JSON and SQLite for validation | Local file access, HTTP read without bearer | Compare health counts with the checked export. Report absent inputs separately from zero counts. | partial |
| Find songs | `GET /api/songs` | No dedicated search command confirmed | Library and Filters | Registry JSON | HTTP read without bearer | Compare a synthetic title with a matching `q` and `limit`. The response total counts only the returned slice. | partial |
| Inspect a song | `GET /api/songs/:id` | No direct detail command confirmed | Overview and Lyrics | Selected song metadata | HTTP read without bearer | Compare a fixture ID, title and lyric availability. Avoid copying lyric content into receipts. | partial |
| Play a mix | `GET /api/audio/:id` | No playback command confirmed | Player and queue | Local full-mix file | HTTP read without bearer, authorized media only | With a licensed fixture, check a byte range and verify audible playback separately. | partial |
| Inspect an optional peer | `GET /api/peer/node`, `GET /api/peer/songs` | No dedicated read command confirmed | No matching peer inventory view confirmed | Enabled peer service | Bearer required | Check the handler for separate unauthorized and disabled responses. Local playback leaves peer state unverified. | partial |
