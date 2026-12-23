import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from services.oauth_support import (
    build_auth_url,
    check_for_code,
    check_for_error,
    extract_validation_url,
    handle_switchable_challenge,
    is_switchable_challenge_page,
    is_totp_page,
)


class OAuthSupportTests(unittest.TestCase):
    def test_build_auth_url_contains_expected_query(self) -> None:
        url = build_auth_url("state-123")
        parsed = urlparse(url)
        query = parse_qs(parsed.query)

        self.assertEqual(query["state"], ["state-123"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertIn("scope", query)

    def test_extract_validation_url_prefers_metadata_url(self) -> None:
        error_text = (
            '[{"error":{"details":[{"metadata":{"validation_url":"https://accounts.google.com/test-link"}}]}}]'
        )
        self.assertEqual(
            extract_validation_url(error_text),
            "https://accounts.google.com/test-link",
        )

    def test_check_for_code_and_error(self) -> None:
        self.assertEqual(
            check_for_code("http://localhost:51121/oauth-callback?code=abc123&state=x"),
            "abc123",
        )
        self.assertEqual(
            check_for_error("http://localhost:51121/oauth-callback?error=access_denied"),
            "access_denied",
        )

    def test_switchable_challenge_classification_and_handler(self) -> None:
        dp_page = SimpleNamespace(url="https://accounts.google.com/v3/signin/challenge/dp?TL=1")
        sel_page = SimpleNamespace(url="https://accounts.google.com/v3/signin/challenge/selection?TL=1")
        totp_page = SimpleNamespace(url="https://accounts.google.com/v3/signin/challenge/totp?TL=1")

        self.assertTrue(is_switchable_challenge_page(dp_page))
        self.assertFalse(is_totp_page(dp_page))
        self.assertFalse(is_switchable_challenge_page(sel_page))
        self.assertTrue(is_totp_page(sel_page))
        self.assertTrue(is_totp_page(totp_page))

        steps: list[tuple[str, str, str]] = []
        tracker = SimpleNamespace(step=lambda name, status, msg="": steps.append((name, status, msg)))

        with patch("services.oauth_support.switch_challenge_to_totp", return_value="clicked_try_another_way"):
            self.assertEqual(handle_switchable_challenge(dp_page, "SECRET", tracker), "clicked_try_another_way")
        with patch("services.oauth_support.switch_challenge_to_totp", return_value="totp_submitted"):
            self.assertEqual(handle_switchable_challenge(sel_page, "SECRET", tracker), "totp_submitted")

        self.assertEqual([s[0] for s in steps], ["切换 2FA 验证", "2FA 验证"])


if __name__ == "__main__":
    unittest.main()
