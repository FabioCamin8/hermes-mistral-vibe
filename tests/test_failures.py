from vibe_core.failures import classify_failure


def test_classify_failure_categories():
    cases = {
        "unsupported ACP agent version '9.9.9'; supported: 3.2.1": "version_unsupported",
        "timed out waiting for session/prompt": "timeout",
        "account gate refused (account_changed)": "account_changed",
        "HTTP 402 Payment Required": "credits_exhausted",
        "credits exhausted for this month": "credits_exhausted",
        "vibe-acp found but no Vibe sign-in was detected. Run: vibe --setup.": "credential_bootstrap",
        "401 Invalid API Key": "auth_failed",
        "unauthorized": "auth_failed",
        "model deepseek-x not found": "model_unavailable",
        "something else entirely": "unknown",
        "429 quota exceeded, retry later": "unknown",  # rate limit is not proof of exhaustion
        "fingerprint_file_unwritable": "unknown",  # storage failure, not an account change
        "": "unknown",
    }
    for message, expected in cases.items():
        assert classify_failure(message) == expected, message
