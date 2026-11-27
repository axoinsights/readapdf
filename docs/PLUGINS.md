# Send-back plugin

readapdf has one optional extension point: a send-back plugin that hands a finished book to some other
system. A stock install has no plugin, so the book page shows no Send button and `POST /api/send/<book_id>`
answers `501 Not Implemented`.

## Contract

Put a module named `notify` on `sys.path` (for example `notify.py` next to `app.py`). The app imports it once at
startup. It must expose:

| Name | Type | Meaning |
|---|---|---|
| `ROUTE_PATH` | `str` | Flask rule the plugin serves, containing `<int:book_id>`, for example `/api/mysend/<int:book_id>` |
| `register_routes(app)` | function | Called once with the Flask app; registers the route at `ROUTE_PATH` |
| `send_book(book_id) -> dict` | function | Sends one book and returns a JSON-able dict with at least `ok` (bool) and an optional `reason` |

When a plugin is loaded, the book page renders a **Send** button that POSTs to `ROUTE_PATH` with the book id filled
in. The player shows `reason` in its notice line when `ok` is false.

## Suggested payload

A plugin is free to send anything. The fields most plugins need are:

- `title`
- `duration_s`
- `language`
- `chapters`
- `url` (the absolute book page URL; build it from `config.PDF2AUDIO_PUBLIC_URL`)

## Logging outcomes

`store.log_send(book_id, status, detail)` appends to the generic `send_log` table and
`store.list_send_log(book_id)` reads it back, newest first. The plugin chooses the status strings.

## Errors

`send_book` should never raise: return `{"ok": False, "reason": "..."}` instead. A non-dict result is reported
by the app as HTTP 502.
