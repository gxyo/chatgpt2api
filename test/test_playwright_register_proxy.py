import unittest

from services.register.playwright_register import _playwright_proxy_config


class PlaywrightProxyConfigTests(unittest.TestCase):
    def test_empty_proxy_is_none(self):
        self.assertIsNone(_playwright_proxy_config(""))
        self.assertIsNone(_playwright_proxy_config("   "))

    def test_plain_http_proxy(self):
        self.assertEqual(
            _playwright_proxy_config("http://127.0.0.1:7890"),
            {"server": "http://127.0.0.1:7890"},
        )

    def test_proxy_without_scheme_defaults_to_http(self):
        self.assertEqual(
            _playwright_proxy_config("proxy.example.com:8080"),
            {"server": "http://proxy.example.com:8080"},
        )

    def test_credentials_are_split_out_of_url(self):
        # Chromium 不认 URL 里的 userinfo，必须拆成 username/password。
        self.assertEqual(
            _playwright_proxy_config("http://alice:s3cret@proxy.example.com:8080"),
            {
                "server": "http://proxy.example.com:8080",
                "username": "alice",
                "password": "s3cret",
            },
        )

    def test_url_encoded_credentials_are_decoded(self):
        self.assertEqual(
            _playwright_proxy_config("http://a%40b:p%40ss@proxy.example.com:8080"),
            {
                "server": "http://proxy.example.com:8080",
                "username": "a@b",
                "password": "p@ss",
            },
        )

    def test_socks5h_is_downgraded_to_socks5(self):
        self.assertEqual(
            _playwright_proxy_config("socks5h://u:p@10.0.0.1:1080"),
            {"server": "socks5://10.0.0.1:1080", "username": "u", "password": "p"},
        )
        self.assertEqual(
            _playwright_proxy_config("socks://10.0.0.1:1080"),
            {"server": "socks5://10.0.0.1:1080"},
        )

    def test_ipv6_host_keeps_brackets(self):
        self.assertEqual(
            _playwright_proxy_config("http://[::1]:8080"),
            {"server": "http://[::1]:8080"},
        )


if __name__ == "__main__":
    unittest.main()
