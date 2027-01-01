# HTTP Server From Scratch

A threaded HTTP/1.1 web server written directly on TCP sockets in pure
Python — **no web framework and no `http.server`**. The request line,
headers, body framing, keep-alive loop, routing, and static-file serving
are all parsed and written by hand, so the whole request/response cycle
is visible in one readable module.

## What it does

- **Thread-per-connection server** — a slow or idle client blocks only
  its own thread, never the accept loop or other clients.
- **HTTP/1.1 keep-alive** — multiple requests over one connection, with
  buffered reads so pipelined bytes are never lost between requests.
- **Router with path parameters** — `GET /api/users/<user_id>`, plus
  query-string parsing and correct `405 Method Not Allowed` responses
  (with an `Allow` header) when a path exists under another method.
- **JSON APIs** — request bodies framed by `Content-Length` or by
  chunked transfer encoding, parsed as JSON on demand, with a clean
  `400` for invalid JSON.
- **Static file serving** — document root with `index.html`, MIME types,
  strong `ETag`s (SHA-256 of the content) and `Last-Modified` dates
  with `304 Not Modified` conditional responses (`If-None-Match` and
  `If-Modified-Since`), `HEAD` support, and single byte-range
  requests (`Range: bytes=...` → `206 Partial Content`, `416` when the
  range starts past the end of the file, `If-Range` honoured so a
  resumed download never splices two versions of a file together).
- **Path-traversal protection** — any path that resolves outside the
  document root (including percent-encoded `../`) is refused.
- **Defensive limits** — caps on request-line length, header block size
  and count, and body size; malformed requests get `400`, oversized
  ones `413`/`414`/`431`, and an idle connection times out instead of
  holding a thread forever.
- **Access logging** — one line per request with method, target, status,
  and handler time.

## How to run it

Requires Python 3.10+. No dependencies to install.

```bash
python3 app.py                  # http://127.0.0.1:8000
python3 app.py --port 9000      # custom port
python3 app.py --root ./www     # custom static document root
```

Then:

```bash
curl http://127.0.0.1:8000/                  # static index page
curl http://127.0.0.1:8000/api/health        # {"status": "ok", ...}
curl http://127.0.0.1:8000/api/users/42      # path parameter demo
curl "http://127.0.0.1:8000/api/search?q=python"
curl -X POST http://127.0.0.1:8000/api/echo \
     -H 'Content-Type: application/json' -d '{"hello": "world"}'
curl -X POST http://127.0.0.1:8000/api/echo \
     -H 'Content-Type: application/json' -H 'Transfer-Encoding: chunked' \
     -d '{"hello": "chunked"}'   # curl streams the body in chunks
curl -H 'Range: bytes=0-99' http://127.0.0.1:8000/style.css  # 206 slice
```

## Run the tests

```bash
python3 -m unittest discover -s tests -v
```

The tests talk to the server over **raw sockets** — the same bytes a
browser sends — covering routing, path parameters, JSON echo, static
files, ETag/304, `If-Modified-Since` (304, past/invalid dates,
`If-None-Match` precedence), byte ranges (206/416, suffix and
open-ended forms, invalid ranges ignored, `If-Range` in both ETag
and date forms), HEAD, traversal refusal,
keep-alive (two requests on
one connection), chunked request bodies (reassembly, extensions,
trailers, oversized/malformed chunks), malformed requests, and 10
concurrent clients.

## How it works

```
client ──TCP──▶ accept loop ──▶ thread per connection
                                   │
                                   ├─ parse request line + headers + body
                                   ├─ Router.dispatch()   (API routes)
                                   ├─ StaticFiles.serve() (fallback)
                                   └─ write response, loop for keep-alive
```

- `http_server.py` — the server itself: `Request`/`Response` types, the
  request parser, `Router`, `StaticFiles`, and `HttpServer`.
- `app.py` — a small demo application (health, users, echo, search)
  showing how routes are registered.
- `www/` — the static site served at `/`.
- `tests/test_server.py` — raw-socket test suite.

### Design decisions worth discussing

- **Why buffered reads?** `recv()` does not respect request boundaries:
  one call can return half a header or two whole requests. A small
  buffer that keeps leftover bytes between requests is what makes
  keep-alive correct.
- **Why thread-per-connection?** It is the simplest model that keeps a
  slow client from stalling everyone else, and it matches how this
  server's sibling project (a socket chat server) isolates clients. The
  trade-off is one thread per open connection, which is fine at this
  scale and wrong at internet scale — that is what event loops
  (asyncio, nginx) are for.
- **Why decode chunked bodies by hand?** Chunked framing is how a
  client streams a body whose length it does not know up front: hex
  size lines, the bytes, a zero chunk, optional trailers. Decoding it
  here shows the framing explicitly — and the defensive details
  matter: the size must be strict hex, each chunk must end in CRLF,
  trailers must be consumed or they corrupt the next keep-alive
  request, the total still obeys the body cap (checked before a
  chunk is read), and `Content-Length` together with chunked is
  rejected with `400` because two competing body lengths is the
  ambiguity request-smuggling attacks exploit. Other transfer
  codings (e.g. `gzip`) still get an honest `501`.
- **How do byte ranges work?** A client that already has part of a
  file (a resumed download, a media player seeking) sends
  `Range: bytes=start-end`, `bytes=start-`, or `bytes=-suffix` (the
  last N bytes) and gets `206` with exactly that slice plus a
  `Content-Range` header saying where it sits in the whole file. The
  end is clamped to the file, a range starting past the end gets
  `416` with `Content-Range: bytes */length`, and an invalid range is
  ignored with a normal `200` — all per RFC 9110. `If-Range` carries
  the ETag of the client's partial copy: if the file has changed
  since, the range is dropped and the whole new file is sent, so two
  versions are never spliced together. Multi-range requests
  (`multipart/byteranges`) are the one simplification: they are
  ignored and answered with the full body, which the RFC allows.
- **Why hash file contents for the ETag?** A content hash changes
  exactly when the bytes change, unlike mtime/size heuristics that can
  collide. The cost is reading the file, which the server does anyway.
- **How do the two conditional headers interact?** `If-None-Match`
  (ETag) is the stronger validator, so when a client sends it,
  `If-Modified-Since` is ignored entirely — that precedence is in
  RFC 9110, and getting it backwards serves stale copies. The date
  form compares at one-second resolution (HTTP dates carry no
  fractions), so the file's mtime is truncated to whole seconds
  before comparing; an invalid date is ignored rather than erroring.
  `If-Range` also accepts the date form, but there the match must be
  exact, not "no newer than".

## Honest limitations

- No TLS/HTTPS, no HTTP/2, no compression, no multi-range
  (`multipart/byteranges`) responses, no WebSockets.
- Static files are read fully into memory; large-file streaming is out
  of scope.
- This is a learning/portfolio project, not a production server — for
  real traffic use a battle-tested server or framework.

## AI assistance

Built with AI assistance (Muse) as part of a weekly portfolio project
series; the design, code, and tests are documented here so every part
can be explained and defended in an interview.
