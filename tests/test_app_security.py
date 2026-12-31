"""app.Handler refuses forged and cross-site actions (actions stubbed out)."""
import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import _path  # noqa: F401
import app


class Security(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calls = []
        cls.patches = [
            mock.patch.dict(app.ACTIONS, {"probe": lambda p: (cls.calls.append(p), {"ok": True, "detail": "probed"})[1],
                                          "boom": lambda p: (_ for _ in ()).throw(OSError("disk full"))}),
            mock.patch.object(app.mg, "read_status", lambda: {"stub": True}),
        ]
        for p in cls.patches:
            p.start()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        for p in reversed(cls.patches):
            p.stop()

    def req(self, method, path, body=None, **headers):
        h = {"Host": "127.0.0.1:8765"}
        h.update({k.replace("_", "-"): v for k, v in headers.items()})
        h = {k: v for k, v in h.items() if v is not None}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data, r

    def post(self, payload, **headers):
        base = {"Content_Type": "application/json", "X_ManageGPU_Token": app.TOKEN}
        base.update(headers)
        body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
        return self.req("POST", "/api/action", body, **base)

    def test_page_carries_the_token_and_cannot_be_framed(self):
        code, page, r = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(app.TOKEN.encode(), page)
        self.assertNotIn(app.TOKEN_PLACEHOLDER, page)
        self.assertEqual(r.getheader("X-Frame-Options"), "DENY")

    def test_own_socket_is_found_in_the_kernel_table(self):
        # the real lookup (not mocked) must find this test's own connection
        self.assertEqual(self.req("GET", "/api/status")[0], 200)

    def test_other_local_user_refused(self):
        # another account could otherwise read the token from the page and act
        self.calls.clear()
        with mock.patch.object(app, "_peer_uid", lambda c, p: 0):
            code, page, _ = self.req("GET", "/")
            self.assertEqual(code, 403)
            self.assertNotIn(app.TOKEN.encode(), page)
            self.assertEqual(self.post({"action": "probe"})[0], 403)
        with mock.patch.object(app, "_peer_uid", lambda c, p: None):  # unknown owner: refuse
            self.assertEqual(self.req("GET", "/api/status")[0], 403)
        self.assertEqual(self.calls, [])

    def test_rebound_host_refused(self):
        self.assertEqual(self.req("GET", "/api/status", Host="attacker.example:8765")[0], 403)
        self.assertEqual(self.post({"action": "probe"}, Host="attacker.example:8765")[0], 403)

    def test_good_action_runs(self):
        code, data, _ = self.post({"action": "probe"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["result"]["detail"], "probed")
        code, _, _ = self.post({"action": "probe"}, Host="localhost:8765", Origin="http://localhost:8765")
        self.assertEqual(code, 200)

    def test_missing_or_wrong_token_refused(self):
        n = len(self.calls)
        self.assertEqual(self.post({"action": "probe"}, X_ManageGPU_Token=None)[0], 403)
        self.assertEqual(self.post({"action": "probe"}, X_ManageGPU_Token="guess")[0], 403)
        self.assertEqual(len(self.calls), n)

    def test_cross_site_simple_request_refused(self):
        # what a hostile page can send without a preflight: text/plain, foreign Origin
        code, _, _ = self.post('{"action":"probe"}', Content_Type="text/plain",
                               Origin="http://evil.example", X_ManageGPU_Token=None)
        self.assertEqual(code, 403)
        self.assertEqual(self.post({"action": "probe"}, Origin="http://evil.example")[0], 403)

    def test_bad_bodies_are_400_not_dropped(self):
        for body in ("[]", "3", "{", '"x"'):
            self.assertEqual(self.post(body)[0], 400, body)
        self.assertEqual(self.post({"action": "nope"})[0], 400)
        self.assertEqual(self.post('{"action": "cap", "mhz": Infinity}')[0], 400)  # int(inf) overflows
        self.assertEqual(self.req("POST", "/api/action", "{}", Content_Type="application/json",
                                  X_ManageGPU_Token=app.TOKEN, Content_Length="-5")[0], 400)

    def test_filesystem_error_is_json(self):
        code, data, _ = self.post({"action": "boom"})
        self.assertEqual(code, 500)
        self.assertIn("disk full", json.loads(data)["detail"])


if __name__ == "__main__":
    unittest.main()
