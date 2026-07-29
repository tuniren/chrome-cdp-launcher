import unittest

import chrome_remote


class ChromeRemoteTests(unittest.TestCase):
    def test_replaces_loopback_websocket_urls(self):
        body = (
            b'[{"webSocketDebuggerUrl":"ws://127.0.0.1:9222/devtools/page/1"},'
            b'{"webSocketDebuggerUrl":"ws://localhost:9333/devtools/page/2"}]'
        )

        result = chrome_remote.replace_websocket_urls(body, "192.168.100.10", 9223)

        self.assertNotIn(b"127.0.0.1", result)
        self.assertNotIn(b"localhost", result)
        self.assertEqual(result.count(b"ws://192.168.100.10:9223"), 2)

    def test_parse_request(self):
        method, target, version, headers = chrome_remote.parse_request(
            b"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:9222\r\nUpgrade: websocket"
        )

        self.assertEqual((method, target, version), ("GET", "/json/version", "HTTP/1.1"))
        self.assertEqual(chrome_remote.header_value(headers, "host"), "127.0.0.1:9222")
        self.assertEqual(chrome_remote.header_value(headers, "UPGRADE"), "websocket")

    def test_port_validation(self):
        chrome_remote.validate_port(9222, "port")
        with self.assertRaises(ValueError):
            chrome_remote.validate_port(0, "port")
        with self.assertRaises(ValueError):
            chrome_remote.validate_port(65536, "port")


if __name__ == "__main__":
    unittest.main()

