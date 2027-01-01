"""Tests drive the server over raw sockets, the way a browser would.

Run from the project root:  python3 -m unittest discover -s tests -v
"""

import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import router  # noqa: E402
from http_server import HttpServer  # noqa: E402


class RawClient:
    """Minimal HTTP client: send raw bytes, parse one response."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.buffer = b""

    def request(self, raw: bytes):
        self.sock.sendall(raw)
        return self.read_response()

    def read_response(self):
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("server closed the connection")
            self.buffer += chunk
        head, _, rest = self.buffer.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split(" ")[1])
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0"))
        while len(rest) < length:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("server closed mid-body")
            rest += chunk
        body, self.buffer = rest[:length], rest[length:]
        return status, headers, body

    def close(self):
        self.sock.close()


class ServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        (root / "index.html").write_text("<h1>home</h1>", encoding="utf-8")
        (root / "hello.txt").write_text("hello static", encoding="utf-8")
        cls.server = HttpServer(
            "127.0.0.1", 0, router=router, static_root=root,
            logger=lambda message: None,
        )
        cls.server.start()
        cls.port = cls.server.port

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls.tmp.cleanup()

    def get(self, path, extra_headers=""):
        client = RawClient(self.port)
        try:
            return client.request(
                f"GET {path} HTTP/1.1\r\nHost: test\r\n"
                f"Connection: close\r\n{extra_headers}\r\n".encode()
            )
        finally:
            client.close()


class TestRouting(ServerTestCase):
    def test_health_endpoint(self):
        status, headers, body = self.get("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_path_parameter(self):
        status, _, body = self.get("/api/users/42")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["id"], "42")

    def test_query_string(self):
        status, _, body = self.get("/api/search?q=python")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["q"], "python")

    def test_unknown_route_is_404_json(self):
        status, _, body = self.get("/nope")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["status"], 404)

    def test_wrong_method_is_405_with_allow(self):
        client = RawClient(self.port)
        try:
            status, headers, _ = client.request(
                b"DELETE /api/health HTTP/1.1\r\nHost: test\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
        finally:
            client.close()
        self.assertEqual(status, 405)
        self.assertIn("GET", headers["allow"])

    def test_post_echo_round_trips_json(self):
        payload = b'{"hello": "world"}'
        client = RawClient(self.port)
        try:
            status, _, body = client.request(
                b"POST /api/echo HTTP/1.1\r\nHost: test\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + payload
            )
        finally:
            client.close()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"you_sent": {"hello": "world"}})

    def test_post_invalid_json_is_400(self):
        client = RawClient(self.port)
        try:
            status, _, _ = client.request(
                b"POST /api/echo HTTP/1.1\r\nHost: test\r\n"
                b"Content-Length: 4\r\nConnection: close\r\n\r\nnope"
            )
        finally:
            client.close()
        self.assertEqual(status, 400)


class TestStaticFiles(ServerTestCase):
    def test_index_served_at_root(self):
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertEqual(body, b"<h1>home</h1>")

    def test_static_file_with_etag_then_304(self):
        status, headers, body = self.get("/hello.txt")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"hello static")
        etag = headers["etag"]
        status, _, body = self.get(
            "/hello.txt", extra_headers=f"If-None-Match: {etag}\r\n"
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_if_modified_since_then_304(self):
        status, headers, body = self.get("/hello.txt")
        self.assertEqual(status, 200)
        last_modified = headers["last-modified"]
        # Sending the advertised date back means "unchanged since
        # then": a bodyless 304 carrying both validators.
        status, headers, body = self.get(
            "/hello.txt",
            extra_headers=f"If-Modified-Since: {last_modified}\r\n",
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers["last-modified"], last_modified)
        self.assertIn("etag", headers)

    def test_if_modified_since_in_the_past_serves_full_body(self):
        status, _, body = self.get(
            "/hello.txt",
            extra_headers=(
                "If-Modified-Since: Thu, 01 Jan 1970 00:00:00 GMT\r\n"
            ),
        )
        self.assertEqual((status, body), (200, b"hello static"))

    def test_invalid_if_modified_since_is_ignored(self):
        # RFC 9110: an invalid date is ignored, not an error.
        status, _, body = self.get(
            "/hello.txt",
            extra_headers="If-Modified-Since: not-a-date\r\n",
        )
        self.assertEqual((status, body), (200, b"hello static"))

    def test_if_none_match_takes_precedence_over_if_modified_since(self):
        # A non-matching ETag means the client's copy is stale, so the
        # file is served even though the date alone would give a 304.
        _, headers, _ = self.get("/hello.txt")
        status, _, body = self.get(
            "/hello.txt",
            extra_headers=(
                'If-None-Match: "stale"\r\n'
                f"If-Modified-Since: {headers['last-modified']}\r\n"
            ),
        )
        self.assertEqual((status, body), (200, b"hello static"))

    def test_head_has_headers_but_no_body(self):
        client = RawClient(self.port)
        try:
            # Read only the head: a HEAD response declares the GET
            # Content-Length but must not send the bytes.
            client.sock.sendall(
                b"HEAD /hello.txt HTTP/1.1\r\nHost: test\r\n"
                b"Connection: close\r\n\r\n"
            )
            data = b""
            while b"\r\n\r\n" not in data:
                data += client.sock.recv(65536)
            head, _, rest = data.partition(b"\r\n\r\n")
            self.assertIn(b"200", head.split(b"\r\n")[0])
            self.assertIn(b"Content-Length: 12", head)
            self.assertEqual(rest, b"")
        finally:
            client.close()

    def test_byte_range_returns_206_slice(self):
        # hello.txt is "hello static" (12 bytes); ranges are inclusive.
        status, headers, body = self.get(
            "/hello.txt", extra_headers="Range: bytes=0-4\r\n"
        )
        self.assertEqual(status, 206)
        self.assertEqual(body, b"hello")
        self.assertEqual(headers["content-range"], "bytes 0-4/12")
        self.assertEqual(headers["content-length"], "5")
        self.assertEqual(headers["accept-ranges"], "bytes")

    def test_open_ended_and_suffix_ranges(self):
        status, headers, body = self.get(
            "/hello.txt", extra_headers="Range: bytes=6-\r\n"
        )
        self.assertEqual((status, body), (206, b"static"))
        self.assertEqual(headers["content-range"], "bytes 6-11/12")
        # Suffix form: the last N bytes.
        status, headers, body = self.get(
            "/hello.txt", extra_headers="Range: bytes=-6\r\n"
        )
        self.assertEqual((status, body), (206, b"static"))
        self.assertEqual(headers["content-range"], "bytes 6-11/12")

    def test_range_end_is_clamped_to_file(self):
        status, headers, body = self.get(
            "/hello.txt", extra_headers="Range: bytes=6-9999\r\n"
        )
        self.assertEqual((status, body), (206, b"static"))
        self.assertEqual(headers["content-range"], "bytes 6-11/12")

    def test_unsatisfiable_range_is_416(self):
        status, headers, _ = self.get(
            "/hello.txt", extra_headers="Range: bytes=12-\r\n"
        )
        self.assertEqual(status, 416)
        self.assertEqual(headers["content-range"], "bytes */12")

    def test_invalid_range_is_ignored_and_full_body_served(self):
        # RFC 9110: an invalid Range header is ignored, not an error.
        # Multi-range is likewise ignored here (no multipart support).
        for bad in ("bytes=5-2", "bytes=-0", "items=0-4", "bytes=0-1,4-5"):
            status, _, body = self.get(
                "/hello.txt", extra_headers=f"Range: {bad}\r\n"
            )
            self.assertEqual((status, body), (200, b"hello static"), bad)

    def test_if_range_mismatch_serves_full_body(self):
        # A resumed download must not splice a slice of a changed file
        # onto bytes from the old version.
        _, headers, _ = self.get("/hello.txt")
        etag = headers["etag"]
        status, _, body = self.get(
            "/hello.txt",
            extra_headers=f"Range: bytes=0-4\r\nIf-Range: {etag}\r\n",
        )
        self.assertEqual((status, body), (206, b"hello"))
        status, _, body = self.get(
            "/hello.txt",
            extra_headers='Range: bytes=0-4\r\nIf-Range: "stale"\r\n',
        )
        self.assertEqual((status, body), (200, b"hello static"))
        # The date form of If-Range: exact Last-Modified match honours
        # the range; any other date drops it.
        status, _, body = self.get(
            "/hello.txt",
            extra_headers=(
                "Range: bytes=0-4\r\n"
                f"If-Range: {headers['last-modified']}\r\n"
            ),
        )
        self.assertEqual((status, body), (206, b"hello"))
        status, _, body = self.get(
            "/hello.txt",
            extra_headers=(
                "Range: bytes=0-4\r\n"
                "If-Range: Thu, 01 Jan 1970 00:00:00 GMT\r\n"
            ),
        )
        self.assertEqual((status, body), (200, b"hello static"))

    def test_path_traversal_is_refused(self):
        for path in ("/../test_server.py", "/%2e%2e/%2e%2e/etc/passwd"):
            status, _, body = self.get(path)
            self.assertEqual(status, 404, path)
            self.assertNotIn(b"root:", body)


class TestChunkedBodies(ServerTestCase):
    def chunked_echo(self, chunks: bytes, extra_headers=b""):
        client = RawClient(self.port)
        try:
            return client.request(
                b"POST /api/echo HTTP/1.1\r\nHost: test\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Connection: close\r\n" + extra_headers + b"\r\n" + chunks
            )
        finally:
            client.close()

    def test_multi_chunk_body_is_reassembled(self):
        # {"hello": "world"} split across three chunks; sizes are hex.
        status, _, body = self.chunked_echo(
            b"6\r\n{\"hell\r\n"
            b"8\r\no\": \"wor\r\n"
            b"4\r\nld\"}\r\n"
            b"0\r\n\r\n"
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"you_sent": {"hello": "world"}})

    def test_chunk_extensions_and_trailers_are_consumed(self):
        # Extension on a chunk, a trailer after the zero chunk, then a
        # second request on the same connection: if the trailer were
        # left unread it would corrupt the next request line.
        client = RawClient(self.port)
        try:
            status, _, body = client.request(
                b"POST /api/echo HTTP/1.1\r\nHost: test\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                b"12;foo=bar\r\n{\"hello\": \"world\"}\r\n"
                b"0\r\nX-Checksum: abc123\r\n\r\n"
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                json.loads(body), {"you_sent": {"hello": "world"}}
            )
            status, _, body = client.request(
                b"GET /api/users/7 HTTP/1.1\r\nHost: test\r\n"
                b"Connection: close\r\n\r\n"
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["id"], "7")
        finally:
            client.close()

    def test_oversized_chunk_is_413_without_sending_it(self):
        # 0xA00001 = 10 MiB + 1, over the body cap; the server must
        # refuse from the declaration alone, before any body bytes.
        status, _, _ = self.chunked_echo(b"a00001\r\n")
        self.assertEqual(status, 413)

    def test_malformed_chunk_size_is_400(self):
        for bad in (b"zz\r\n", b"0x10\r\n", b"-1\r\n", b"\r\n"):
            status, _, _ = self.chunked_echo(bad)
            self.assertEqual(status, 400, bad)

    def test_chunk_without_trailing_crlf_is_400(self):
        status, _, _ = self.chunked_echo(b"2\r\n{}XX0\r\n\r\n")
        self.assertEqual(status, 400)

    def test_content_length_with_chunked_is_400(self):
        # Two competing body framings is the classic smuggling shape.
        status, _, _ = self.chunked_echo(
            b"0\r\n\r\n", extra_headers=b"Content-Length: 2\r\n"
        )
        self.assertEqual(status, 400)


class TestProtocol(ServerTestCase):
    def test_keep_alive_serves_two_requests_on_one_connection(self):
        client = RawClient(self.port)
        try:
            status, headers, _ = client.request(
                b"GET /api/health HTTP/1.1\r\nHost: test\r\n\r\n"
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers["connection"], "keep-alive")
            status, _, body = client.request(
                b"GET /api/users/7 HTTP/1.1\r\nHost: test\r\n"
                b"Connection: close\r\n\r\n"
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["id"], "7")
        finally:
            client.close()

    def test_malformed_request_line_is_400(self):
        client = RawClient(self.port)
        try:
            status, _, _ = client.request(b"this is not http\r\n\r\n")
        finally:
            client.close()
        self.assertEqual(status, 400)

    def test_unsupported_transfer_encoding_is_501_not_misparsed(self):
        client = RawClient(self.port)
        try:
            status, _, _ = client.request(
                b"POST /api/echo HTTP/1.1\r\nHost: test\r\n"
                b"Transfer-Encoding: gzip\r\n\r\n"
            )
        finally:
            client.close()
        self.assertEqual(status, 501)

    def test_post_without_content_length_is_411(self):
        client = RawClient(self.port)
        try:
            status, _, _ = client.request(
                b"POST /api/echo HTTP/1.1\r\nHost: test\r\n"
                b"Connection: close\r\n\r\n"
            )
        finally:
            client.close()
        self.assertEqual(status, 411)

    def test_concurrent_clients_all_served(self):
        clients = [RawClient(self.port) for _ in range(10)]
        try:
            for client in clients:
                client.sock.sendall(
                    b"GET /api/health HTTP/1.1\r\nHost: test\r\n"
                    b"Connection: close\r\n\r\n"
                )
            for client in clients:
                status, _, _ = client.read_response()
                self.assertEqual(status, 200)
        finally:
            for client in clients:
                client.close()


if __name__ == "__main__":
    unittest.main()
