"""A doc just written is announced on the live stream (`event: doc`, its path and the AI
that wrote it), so an editor open on it can say so. Only the people allowed to read the
doc hear about it: a private doc's name never reaches anyone else."""
import json
import socket
import sys
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
for p in (str(TESTS_DIR.parent / "src"), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from harness import AtlasServer  # noqa: E402
from test_admin import (  # noqa: E402
    ADMIN_EMAIL, ADMIN_PASSWORD, VIEWER_EMAIL, VIEWER_PASSWORD, cloud_env, csrf_token_for,
    file_store_of, seed_admin_and_viewer, session_cookie)
from test_mcp_sessions import _token  # noqa: E402
from test_mcp_tools import _call  # noqa: E402


class _Stream:
    """/api/events read over a raw socket: the response never ends."""

    def __init__(self, port, cookie):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.sendall(f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                          f"Cookie: {cookie}\r\n\r\n".encode())
        self.buf = b""
        assert self._until(b": connected\n\n"), self.buf

    def _until(self, needle, timeout=5.0):
        end = time.monotonic() + timeout
        while needle not in self.buf and time.monotonic() < end:
            self.sock.settimeout(max(0.05, end - time.monotonic()))
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            self.buf += chunk
        return needle in self.buf

    def docs(self, wait_for):
        """The doc events received, once one naming `wait_for` is in."""
        self._until(json.dumps(wait_for).encode())
        return [json.loads(block.split(b"\ndata: ", 1)[1])
                for block in self.buf.split(b"\n\n") if block.startswith(b"event: doc\n")]

    def close(self):
        self.sock.close()


class TestDocEvents(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = AtlasServer(extra_env=cloud_env())
        cls.srv.start()
        seed_admin_and_viewer(file_store_of(cls.srv))
        cls.cookie = session_cookie(cls.srv, ADMIN_EMAIL, ADMIN_PASSWORD)
        cls.csrf = csrf_token_for(cls.srv, cls.cookie)
        cls.viewer = session_cookie(cls.srv, VIEWER_EMAIL, VIEWER_PASSWORD)
        for path, private in (("notes/secret.md", True), ("notes/open.md", False)):
            cls._put({"path": path, "content": "# Doc\n", "private": private})

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    @classmethod
    def _put(cls, body):
        resp = cls.srv.request("PUT", "/api/file", json_body=body,
                               headers={"Cookie": cls.cookie, "X-CSRF-Token": cls.csrf})
        assert resp.status == 200, resp.status

    def setUp(self):
        self.streams = []

    def tearDown(self):
        for s in self.streams:
            s.close()

    def _stream(self, cookie):
        self.streams.append(_Stream(self.srv.port, cookie))
        return self.streams[-1]

    def test_a_written_doc_reaches_only_those_who_may_read_it(self):
        admin, viewer = self._stream(self.cookie), self._stream(self.viewer)
        # The private one first: by the time the open one arrives, a leak would be in.
        self._put({"path": "notes/secret.md", "content": "# Doc\n\nedited\n"})
        self._put({"path": "notes/open.md", "content": "# Doc\n\nedited\n"})
        self.assertEqual(viewer.docs("notes/open.md"), [{"path": "notes/open.md", "ai": None}])
        self.assertEqual([d["path"] for d in admin.docs("notes/open.md")],
                         ["notes/secret.md", "notes/open.md"])

    def test_an_agent_write_names_its_ai(self):
        admin = self._stream(self.cookie)
        token = _token(self.srv, "agent@test.local", ADMIN_EMAIL)
        is_error, _ = _call(self.srv, token, "create_doc",
                            {"path": "notes/by-claude.md", "content": "# By Claude\n", "ai": "claude"})
        self.assertFalse(is_error)
        self.assertIn({"path": "notes/by-claude.md", "ai": "claude"}, admin.docs("notes/by-claude.md"))


if __name__ == "__main__":
    unittest.main()
