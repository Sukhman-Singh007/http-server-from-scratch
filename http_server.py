"""A small HTTP/1.1 server built directly on TCP sockets.

No web framework and no ``http.server``: the request line, headers, body,
keep-alive loop, routing, and static-file serving are all parsed and
written here, using only the Python standard library's socket and
threading primitives.

Design notes
------------
* One daemon thread per connection. A slow or idle client therefore
  blocks only its own thread, never the accept loop or other clients.
* HTTP/1.1 keep-alive: a connection serves requests in a loop until the
  client sends ``Connection: close``, the client goes away, or the idle
  timeout fires.
* Bodies are framed by ``Content-Length`` or by chunked transfer
  encoding (``Transfer-Encoding: chunked``). Other transfer codings
  (e.g. ``gzip``) are rejected with 501 rather than being mis-parsed,
  and a request carrying both ``Content-Length`` and chunked framing
  is rejected with 400: two competing body lengths is exactly the
  ambiguity request-smuggling attacks exploit.
* Hard limits on the request line, header block, and body size keep a
  single connection from making the server buffer unbounded data.
* Static files are resolved inside the document root and any path that
  escapes it (``../`` traversal, including percent-encoded forms) is
  refused before the filesystem is touched.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, unquote, urlsplit

MAX_REQUEST_LINE = 8 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_HEADERS = 100
MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_CHUNK_LINE = 8 * 1024  # chunk-size line, including any extensions
MAX_TRAILER_BYTES = 64 * 1024
MAX_TRAILERS = 100

REASONS = {
    200: "OK",
    201: "Created",
    204: "No Content",
    206: "Partial Content",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    411: "Length Required",
    413: "Content Too Large",
    416: "Range Not Satisfiable",
    414: "URI Too Long",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    501: "Not Implemented",
    505: "HTTP Version Not Supported",
}


class HttpError(Exception):
    """An error that maps directly onto an HTTP error response."""

    def __init__(self, status: int, message: str = "") -> None:
        self.status = status
        self.message = message or REASONS.get(status, "Error")
        super().__init__(f"{status} {self.message}")


@dataclass
class Request:
    method: str
    target: str
    path: str
    query: dict[str, list[str]]
    version: str
    headers: dict[str, str]
    body: bytes
    params: dict[str, str] = field(default_factory=dict)
    client_address: tuple = ()

    def header(self, name: str, default: str | None = None) -> str | None:
        return self.headers.get(name.lower(), default)

    def json(self):
        """Parse the body as JSON, raising a 400 HttpError if invalid."""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HttpError(400, "Request body is not valid JSON") from exc


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    content_type: str = "text/plain; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def text(cls, text: str, status: int = 200) -> "Response":
        return cls(status=status, body=text.encode("utf-8"))

    @classmethod
    def html(cls, html: str, status: int = 200) -> "Response":
        return cls(
            status=status,
            body=html.encode("utf-8"),
            content_type="text/html; charset=utf-8",
        )

    def with_headers(self, extra: dict[str, str]) -> "Response":
        self.headers.update(extra)
        return self

    @classmethod
    def json(cls, data, status: int = 200) -> "Response":
        return cls(
            status=status,
            body=json.dumps(data).encode("utf-8"),
            content_type="application/json",
        )

    def to_bytes(self, *, head_only: bool = False, keep_alive: bool = True) -> bytes:
        reason = REASONS.get(self.status, "")
        lines = [f"HTTP/1.1 {self.status} {reason}"]
        headers = dict(self.headers)
        headers.setdefault("Content-Type", self.content_type)
        # 204 and 304 must not carry a body; Content-Length: 0 is legal
        # for both and keeps framing unambiguous for the client.
        body = b"" if self.status in (204, 304) else self.body
        headers.setdefault("Content-Length", str(len(body)))
        headers.setdefault("Connection", "keep-alive" if keep_alive else "close")
        headers.setdefault("Server", "http-server-from-scratch")
        for name, value in headers.items():
            lines.append(f"{name}: {value}")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        return head if head_only else head + body


Handler = Callable[[Request], Response]


class Router:
    """Exact-segment routing with ``<name>`` path parameters.

    ``router.add("GET", "/users/<id>", handler)`` matches ``/users/42``
    and exposes ``request.params["id"] == "42"``. A path that matches a
    pattern under a different method yields 405 with an ``Allow`` header
    instead of a misleading 404.
    """

    def __init__(self) -> None:
        self._routes: list[tuple[str, re.Pattern, Handler]] = []

    def add(self, method: str, pattern: str, handler: Handler) -> None:
        parts = []
        for segment in pattern.split("/"):
            if segment.startswith("<") and segment.endswith(">"):
                name = segment[1:-1]
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                    raise ValueError(f"invalid route parameter: {segment!r}")
                parts.append(f"(?P<{name}>[^/]+)")
            else:
                parts.append(re.escape(segment))
        regex = "/".join(parts)
        self._routes.append((method.upper(), re.compile(f"^{regex}$"), handler))

    def route(self, method: str, pattern: str):
        def decorator(handler: Handler) -> Handler:
            self.add(method, pattern, handler)
            return handler

        return decorator

    def dispatch(self, request: Request) -> Response | None:
        """Return a handler's response, a 405, or None (no route)."""
        allowed: list[str] = []
        for method, regex, handler in self._routes:
            match = regex.match(request.path)
            if not match:
                continue
            if method != request.method:
                allowed.append(method)
                continue
            request.params = {k: unquote(v) for k, v in match.groupdict().items()}
            return handler(request)
        if allowed:
            response = Response.json(
                {"error": "method not allowed"}, status=405
            )
            response.headers["Allow"] = ", ".join(sorted(set(allowed)))
            return response
        return None


class _BufferedReader:
    """Buffered reads over a socket, so keep-alive pipelining is safe.

    Bytes read past the end of one request stay in the buffer and become
    the start of the next request on the same connection.
    """

    def __init__(self, conn: socket.socket) -> None:
        self._conn = conn
        self._buffer = b""

    def read_until(
        self,
        delimiter: bytes,
        limit: int,
        *,
        too_large: HttpError | None = None,
    ) -> bytes:
        while delimiter not in self._buffer:
            if len(self._buffer) > limit:
                raise too_large or HttpError(
                    431, "Request header block too large"
                )
            chunk = self._conn.recv(65536)
            if not chunk:
                raise ConnectionError("client closed the connection")
            self._buffer += chunk
        index = self._buffer.index(delimiter) + len(delimiter)
        if index > limit:
            raise too_large or HttpError(431, "Request header block too large")
        data, self._buffer = self._buffer[:index], self._buffer[index:]
        return data

    def read_line(self, limit: int, *, too_large: HttpError) -> bytes:
        """Read one CRLF-terminated line, returned without the CRLF."""
        return self.read_until(b"\r\n", limit, too_large=too_large)[:-2]

    def read_exactly(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self._conn.recv(min(65536, count - len(self._buffer)))
            if not chunk:
                raise ConnectionError("client closed mid-body")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data


def _read_chunked_body(reader: _BufferedReader) -> bytes:
    """Decode a ``Transfer-Encoding: chunked`` request body.

    Wire format (RFC 9112 section 7.1): repeated blocks of
    ``<hex-size>[;extensions] CRLF <size bytes> CRLF``, ended by a
    zero-size chunk followed by optional trailer header lines and a
    final empty line. Trailers are validated and consumed — consuming
    them is what keeps the next keep-alive request aligned — but not
    exposed to handlers. The decoded body obeys the same
    ``MAX_BODY_BYTES`` cap as a ``Content-Length`` body, checked
    *before* each chunk is read so an oversized declaration is
    refused without buffering it.
    """
    body = bytearray()
    while True:
        line = reader.read_line(
            MAX_CHUNK_LINE,
            too_large=HttpError(400, "Chunk-size line too long"),
        )
        size_text = line.split(b";", 1)[0].strip()  # extensions ignored
        # Strict hex only: int(..., 16) alone would also accept
        # "0x10", "+10", and "1_0", none of which are legal here.
        if not re.fullmatch(rb"[0-9A-Fa-f]+", size_text):
            raise HttpError(400, "Invalid chunk size")
        size = int(size_text, 16)
        if size == 0:
            break
        if len(body) + size > MAX_BODY_BYTES:
            raise HttpError(413, "Request body too large")
        body += reader.read_exactly(size)
        if reader.read_exactly(2) != b"\r\n":
            raise HttpError(400, "Chunk not followed by CRLF")
    # Trailer section: header lines until an empty line.
    trailer_bytes = 0
    for _ in range(MAX_TRAILERS + 1):
        line = reader.read_line(
            MAX_TRAILER_BYTES,
            too_large=HttpError(431, "Trailer section too large"),
        )
        trailer_bytes += len(line) + 2
        if trailer_bytes > MAX_TRAILER_BYTES:
            raise HttpError(431, "Trailer section too large")
        if not line:
            return bytes(body)
        if line[0:1] in (b" ", b"\t") or b":" not in line:
            raise HttpError(400, "Malformed trailer line")
    raise HttpError(431, "Too many trailers")


def parse_request(reader: _BufferedReader, client_address: tuple) -> Request:
    """Parse one HTTP request from a buffered socket reader."""
    raw_head = reader.read_until(b"\r\n\r\n", MAX_HEADER_BYTES)
    if len(raw_head) > MAX_HEADER_BYTES:
        raise HttpError(431, "Request header block too large")
    try:
        head_text = raw_head.decode("latin-1")
    except UnicodeDecodeError as exc:  # latin-1 cannot fail; defensive
        raise HttpError(400, "Undecodable request head") from exc
    lines = head_text[:-4].split("\r\n")
    request_line = lines[0]
    if len(request_line.encode("latin-1")) > MAX_REQUEST_LINE:
        raise HttpError(414, "Request line too long")
    parts = request_line.split(" ")
    if len(parts) != 3 or not parts[0].isalpha() or not parts[0].isupper():
        raise HttpError(400, "Malformed request line")
    method, target, version = parts
    if version not in ("HTTP/1.0", "HTTP/1.1"):
        raise HttpError(505, "Only HTTP/1.0 and HTTP/1.1 are supported")
    if not target.startswith("/"):
        raise HttpError(400, "Only origin-form request targets are supported")

    header_lines = lines[1:]
    if len(header_lines) > MAX_HEADERS:
        raise HttpError(431, "Too many headers")
    headers: dict[str, str] = {}
    for line in header_lines:
        if not line or line[0] in " \t" or ":" not in line:
            raise HttpError(400, "Malformed header line")
        name, _, value = line.partition(":")
        name = name.strip().lower()
        if not name or " " in name:
            raise HttpError(400, "Malformed header name")
        value = value.strip()
        # Repeated headers are combined per RFC 9110 section 5.2.
        headers[name] = f"{headers[name]}, {value}" if name in headers else value

    body = b""
    if "transfer-encoding" in headers:
        codings = [
            coding.strip().lower()
            for coding in headers["transfer-encoding"].split(",")
        ]
        if codings != ["chunked"]:
            raise HttpError(
                501,
                "Only chunked transfer encoding is supported",
            )
        if "content-length" in headers:
            # Two competing framings: reject rather than guess which
            # one a downstream parser would honour (smuggling risk).
            raise HttpError(
                400,
                "Content-Length with chunked transfer encoding",
            )
        body = _read_chunked_body(reader)
    elif "content-length" in headers:
        raw_length = headers["content-length"]
        if not raw_length.isdigit():
            raise HttpError(400, "Invalid Content-Length")
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            raise HttpError(413, "Request body too large")
        body = reader.read_exactly(length)
    elif method in ("POST", "PUT", "PATCH"):
        raise HttpError(411, "Content-Length is required")

    split = urlsplit(target)
    return Request(
        method=method,
        target=target,
        path=unquote(split.path),
        query=parse_qs(split.query),
        version=version,
        headers=headers,
        body=body,
        client_address=client_address,
    )


def _parse_byte_range(
    header: str, length: int
) -> tuple[int, int] | None | str:
    """Parse a single ``Range: bytes=...`` header (RFC 9110 §14.2).

    Returns an inclusive ``(start, end)`` pair for a satisfiable range,
    ``"unsatisfiable"`` for a well-formed range that lies entirely past
    the end of the representation (the caller answers 416), or ``None``
    when the header should be ignored and the full body served — which
    is what the RFC prescribes for an invalid range, an unknown unit,
    and (as a simplification here) a multi-range request, whose
    ``multipart/byteranges`` response this server does not generate.

    The three single-range forms are ``bytes=start-end`` (end is
    clamped to the last byte), ``bytes=start-`` (to the end), and
    ``bytes=-suffix`` (the last ``suffix`` bytes — how a client that
    only wants a file's tail, e.g. a log, asks for it).
    """
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    match = re.fullmatch(r"\s*(\d*)\s*-\s*(\d*)\s*", spec)
    if match is None:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if length == 0:
        return "unsatisfiable"
    if not first:  # suffix range: the last N bytes
        suffix = int(last)
        if suffix == 0:
            return None  # a zero-length suffix is invalid, not empty
        return (max(0, length - suffix), length - 1)
    start = int(first)
    if last and int(last) < start:
        return None  # end before start: invalid, ignore the header
    if start >= length:
        return "unsatisfiable"
    end = min(int(last), length - 1) if last else length - 1
    return (start, end)


def _parse_http_date(value: str) -> datetime | None:
    """Parse an HTTP-date, or None if it is not a valid one.

    Conditional headers with an invalid date are ignored (RFC 9110
    section 13.1.3), never treated as an error. A date with no zone
    information (the ``-0000`` form) is read as UTC, as HTTP dates are
    always GMT.
    """
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class StaticFiles:
    """Serve files from a document root, safely.

    Directory requests serve ``index.html`` when present. Responses carry
    a strong ETag (SHA-256 of the content) and a ``Last-Modified`` date,
    so a repeat request gets a bodyless 304 instead of the file again —
    via ``If-None-Match`` (exact, content-based) or ``If-Modified-Since``
    (the older, date-based form). Single byte-range requests
    (``Range: bytes=...``) get a 206 with just the requested slice — the
    mechanism resumable downloads and media seeking are built on — or a
    416 when the range starts past the end of the file.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    def resolve(self, url_path: str) -> Path | None:
        """Map a URL path into the root, or None if it escapes/misses."""
        relative = url_path.lstrip("/")
        candidate = (self.root / relative).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            return None  # path traversal attempt
        if candidate.is_dir():
            index = candidate / "index.html"
            return index if index.is_file() else None
        return candidate if candidate.is_file() else None

    def serve(self, request: Request) -> Response | None:
        if request.method not in ("GET", "HEAD"):
            return None
        path = self.resolve(request.path)
        if path is None:
            return None
        data = path.read_bytes()
        etag = f'"{hashlib.sha256(data).hexdigest()}"'
        # HTTP dates have one-second resolution, so the modification
        # time is truncated to whole seconds before it is advertised
        # or compared — otherwise a file written at 12:00:00.9 would
        # never match the "12:00:00" a client sends back, and every
        # conditional request would miss by a fraction of a second.
        modified = datetime.fromtimestamp(
            int(path.stat().st_mtime), tz=timezone.utc
        )
        last_modified = formatdate(modified.timestamp(), usegmt=True)
        validators = {"ETag": etag, "Last-Modified": last_modified}
        if request.header("if-none-match") == etag:
            return Response(status=304, headers=validators)
        if request.header("if-none-match") is None:
            # If-Modified-Since is only evaluated when If-None-Match is
            # absent (RFC 9110 section 13.2.2 precedence): the ETag is
            # the stronger validator, so a client that sent one has its
            # answer from that alone. An invalid date is ignored.
            since = _parse_http_date(
                request.header("if-modified-since") or ""
            )
            if since is not None and modified <= since:
                return Response(status=304, headers=validators)
        content_type = (
            mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        if content_type.startswith("text/"):
            content_type += "; charset=utf-8"
        headers = {
            **validators,
            "Cache-Control": "public, max-age=60",
            "Accept-Ranges": "bytes",
        }
        range_header = request.header("range")
        # If-Range guards a resumed download: the client sends the ETag
        # (or Last-Modified date) of the copy it already has part of,
        # and the range is honoured only if the file is still that same
        # version — otherwise the client needs the whole new file, not
        # a slice of it spliced onto bytes from the old one. The date
        # form must match exactly, unlike If-Modified-Since's <=.
        if_range = request.header("if-range")
        if_range_matches = if_range is None or if_range == etag or (
            _parse_http_date(if_range) == modified
        )
        if range_header and if_range_matches:
            parsed = _parse_byte_range(range_header, len(data))
            if parsed == "unsatisfiable":
                return Response.json(
                    {"error": "range not satisfiable", "status": 416},
                    status=416,
                ).with_headers(
                    {"Content-Range": f"bytes */{len(data)}", **headers}
                )
            if parsed is not None:
                start, end = parsed
                return Response(
                    status=206,
                    body=data[start : end + 1],
                    content_type=content_type,
                    headers={
                        **headers,
                        "Content-Range": f"bytes {start}-{end}/{len(data)}",
                    },
                )
        return Response(
            status=200, body=data, content_type=content_type, headers=headers
        )


class HttpServer:
    """Threaded HTTP server: router first, static files as fallback."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8000,
        *,
        router: Router | None = None,
        static_root: str | Path | None = None,
        idle_timeout: float = 30.0,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.router = router or Router()
        self.static = StaticFiles(static_root) if static_root else None
        self.idle_timeout = idle_timeout
        self._log = logger or (lambda message: print(message, flush=True))
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    @property
    def address(self) -> tuple:
        if self._socket is None:
            return (self.host, self.port)
        return self._socket.getsockname()

    def start(self) -> None:
        """Bind, listen, and accept connections on a background thread."""
        if self._socket is not None:
            raise RuntimeError("server is already running")
        self._stopping.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(128)
        sock.settimeout(0.2)  # so stop() is noticed promptly
        self._socket = sock
        self.port = sock.getsockname()[1]
        self._thread = threading.Thread(
            target=self._accept_loop, name="http-accept", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        if self._socket is not None:
            try:
                self._socket.close()
            finally:
                self._socket = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def serve_forever(self) -> None:
        self.start()
        self._log(f"Listening on http://{self.host}:{self.port} (Ctrl-C to stop)")
        try:
            while not self._stopping.is_set():
                time.sleep(0.2)
        except KeyboardInterrupt:
            self._log("Shutting down")
        finally:
            self.stop()

    def _accept_loop(self) -> None:
        assert self._socket is not None
        while not self._stopping.is_set():
            try:
                conn, address = self._socket.accept()
            except socket.timeout:
                continue
            except OSError:
                break  # socket closed by stop()
            threading.Thread(
                target=self._handle_connection,
                args=(conn, address),
                daemon=True,
            ).start()

    def _handle_connection(self, conn: socket.socket, address: tuple) -> None:
        conn.settimeout(self.idle_timeout)
        reader = _BufferedReader(conn)
        try:
            while not self._stopping.is_set():
                try:
                    request = parse_request(reader, address)
                except HttpError as error:
                    self._send_error(conn, error, keep_alive=False)
                    return
                keep_alive = self._wants_keep_alive(request)
                started = time.perf_counter()
                try:
                    response = self._dispatch(request)
                except HttpError as error:
                    response = self._error_response(error)
                except Exception:  # a handler bug must not kill the thread
                    response = self._error_response(HttpError(500))
                elapsed_ms = (time.perf_counter() - started) * 1000
                self._log(
                    f"{address[0]}:{address[1]} {request.method} "
                    f"{request.target} -> {response.status} "
                    f"({elapsed_ms:.1f} ms)"
                )
                try:
                    conn.sendall(
                        response.to_bytes(
                            head_only=request.method == "HEAD",
                            keep_alive=keep_alive,
                        )
                    )
                except OSError:
                    return
                if not keep_alive:
                    return
        except (ConnectionError, socket.timeout, OSError):
            return  # client went away or idled out; nothing to report
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _wants_keep_alive(request: Request) -> bool:
        connection = (request.header("connection") or "").lower()
        if "close" in connection:
            return False
        if request.version == "HTTP/1.0":
            return "keep-alive" in connection
        return True  # HTTP/1.1 defaults to keep-alive

    def _dispatch(self, request: Request) -> Response:
        response = self.router.dispatch(request)
        if response is not None:
            return response
        if self.static is not None:
            response = self.static.serve(request)
            if response is not None:
                return response
        raise HttpError(404, f"No route or file for {request.path}")

    @staticmethod
    def _error_response(error: HttpError) -> Response:
        return Response.json(
            {"error": error.message, "status": error.status},
            status=error.status,
        )

    def _send_error(
        self, conn: socket.socket, error: HttpError, *, keep_alive: bool
    ) -> None:
        try:
            conn.sendall(
                self._error_response(error).to_bytes(keep_alive=keep_alive)
            )
        except OSError:
            pass
