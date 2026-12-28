"""Detection must block credentials without rejecting ordinary source code."""
import json
import os
import time
import unittest
from unittest.mock import patch

from harness.security import check_secrets, has_secrets, redact

# Built at run time so this file holds no literal that looks like a live credential.
GITHUB = "ghp_" + "a1B2" * 9
VALUE = "9fK2" + "mQx81ZpL"

SAFE = {
    "python": [
        "token = getToken()", "token = os.environ['API_TOKEN']", "password: str", "password: str = ''",
        "def login(user: str, password: str | None = None) -> Token:", "secret = settings.secret",
        "token = tokens[index + 1]", "api_key = config.get('api_key')", "password = getpass('Password: ')",
        "self.token = token", "if token == 'identifier':", "SECRET_NAME = 'prod/db/password-v2'",
        "password = 'changeme'", "api_key = 'your-api-key-here'", "token = '<token>'",
        "headers = {'Authorization': f'Bearer {token}'}", "token = 'xxxxxxxxxxxxxxxx'",
        "password = 'test1234'", "password_field = 'input#password'", "secret = f'{prefix}-{name}'",
        "TOKEN_URL = 'https://auth.internal/oauth2/v1/token'", "token = '{{ vault_token }}'",
        "tokenizer = 'cl100k_base'", "# The bearer authentication scheme", "password = 'password123'"],
    "typescript": [
        "password: string", "password: string;", "interface A { token?: string; secret: Buffer }",
        "const token = await getToken();", "const token: string = req.headers.authorization;",
        "type Secret = 'primary' | 'secondary'", "authorization: `Bearer ${token}`",
        "const apiKey = process.env.API_KEY!", "token: 'keyword'", "password => validate(password)",
        "const secret = 'SESSION_SECRET_V2'", "labels = { password: 'Enter your password' }",
        "token: accessTokenFromLocalStorage", "secret: 'accessTokenFromLocalStorage'"],
    "json": [
        '{"password": {"type": "string", "minLength": 12}}', '{"token": null}', '{"token": "string"}',
        '{"secret": "arn:aws:secretsmanager:region:name"}', '{"apiKey": "${API_KEY}"}',
        '{"password": "********"}', '{"tokens": 128000}', '{"authorization": "required"}'],
    "yaml": [
        "password: string", "token: ${{ secrets.GITHUB_TOKEN }}", "secret: *default", "password: !vault name",
        "secretName: 'db-credentials'", "api_key: 'REPLACE_ME'", "token: \"$CI_JOB_TOKEN\"",
        "secretKeyRef: {name: app, key: password}"],
}
UNSAFE = {
    "python": [
        f"password = '{VALUE}'", f'API_KEY: str = "{VALUE}"', f"connect(password='{VALUE}')",
        f"os.environ['API_KEY'] = '{VALUE}'", f"config = {{'secret': r'{VALUE}'}}",
        f"token='abc', secret='{VALUE}'",
        "token = '" + "eyJh1." * 200 + "'", "password = 'Tr0ub4dor&3'", "password = 'hunter22'", f"token = '{GITHUB}'", f"x = '{GITHUB}'",
        "token = '" + "xKqPzWvRtYbNmLsD" + "'"],
    "typescript": [
        f"const apiKey = '{VALUE}';", f"const password: string = `{VALUE}`", f"clientSecret: \"{VALUE}\",",
        f"fetch(url, {{headers: {{Authorization: 'Bearer {VALUE}'}}}})",
        "authorization: 'Basic " + "dXNlcjpwYXNzd29yZDE=" + "'"],
    "json": [
        json.dumps({"password": VALUE}), json.dumps({"api-key": VALUE}), json.dumps({"a": {"token": GITHUB}}),
        json.dumps({"aws_secret_access_key": "wJalrXUtnFEMI/K7MDENG/" + "bPxRfiCYzz"}),
        json.dumps({"body": json.dumps({"password": VALUE})}),
        json.dumps({"private_key": "-----BEGIN RSA " + "PRIVATE KEY-----\nMII"})],
    "yaml": [
        f"password: '{VALUE}'", f'db:\n  secret: "{VALUE}"', "key: AKIA" + "ABCDEFGHIJKLMNOP",
        "token: glpat-" + "a1B2c3D4e5F6g7H8i9J0", "slack: xoxb-" + "123456789012-abcdefABCDEF"],
}


class SecretTests(unittest.TestCase):
    def test_ordinary_code_is_accepted(self):
        for language, lines in SAFE.items():
            for line in lines:
                with self.subTest(language=language, line=line):
                    check_secrets(line)
                    check_secrets({"content": f"before\n{line}\nafter"})
                    self.assertEqual(redact(line), line)

    def test_credentials_are_blocked_and_redacted(self):
        for language, lines in UNSAFE.items():
            for line in lines:
                with self.subTest(language=language, line=line):
                    with self.assertRaisesRegex(ValueError, "credential"):
                        check_secrets(line)
                    self.assertTrue(has_secrets({"content": f"before\n{line}\nafter"}))
                    clean = redact(f"before\n{line}\nafter")
                    self.assertFalse(has_secrets(clean))
                    self.assertFalse(has_secrets([clean]))
                    self.assertTrue(clean.startswith("before\n"))
                    for value in (VALUE, GITHUB):
                        self.assertNotIn(value, clean)

    def test_known_environment_values_are_blocked_in_any_form(self):
        with patch.dict(os.environ, {"SERVICE_PASSWORD": "plain words", "SHORT_TOKEN": "abc"}):
            self.assertTrue(has_secrets("say plain words here"))
            self.assertEqual(redact("say plain words here"), "say [REDACTED] here")
            self.assertFalse(has_secrets("abc"))

    def test_detection_time_stays_linear(self):
        start = time.monotonic()
        for text in ("token " * 100_000, "token" + " " * 500_000, "password: a" * 50_000,
                     "token='" + "Aa" * 300_000, "secret=" + "\\" * 500_000, "Aa1" * 300_000):
            has_secrets(text)
        self.assertLess(time.monotonic() - start, 10)
