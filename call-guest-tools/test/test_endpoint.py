"""The endpoint scripts, the launcher and the README keep their settings contract."""
import os
import re
import subprocess
import unittest
from pathlib import Path

CODE = Path(os.environ.get("MALRUNAR_CALL_GUEST_TOOLS_CODE") or Path(__file__).resolve().parent.parent)
PREFIX = "MALRUNAR_CALL_GUEST_TOOLS_"


def run(script, **settings):
    env = {"PATH": os.environ["PATH"], **{PREFIX + key: value for key, value in settings.items()}}
    pam = {"PAM_USER": env.pop(PREFIX + "PAM_USER")} if PREFIX + "PAM_USER" in env else {}
    return subprocess.run([str(CODE / script)], env={**env, **pam}, input="secret", capture_output=True, text=True,
                          timeout=30, check=False)


class RequiredSettingTests(unittest.TestCase):
    def assert_names(self, result, name):
        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertIn(PREFIX + name, result.stderr)

    def test_media_receiver_needs_a_controller_and_numbers(self):
        self.assert_names(run("endpoint/media-receiver"), "CONTROLLER_URL")
        self.assert_names(run("endpoint/media-receiver", UDP_PORT="x"), "UDP_PORT")

    def test_xrdp_auth_needs_user_and_secret_file(self):
        self.assert_names(run("endpoint/xrdp-auth"), "RDP_USER")
        self.assert_names(run("endpoint/xrdp-auth", RDP_USER="owner", PAM_USER="owner"), "RDP_SECRET_FILE")

    def test_capture_api_rejects_bad_values(self):
        for name, value in (("CAPTURE_PORT", "x"), ("CAPTURE_PORT", "70000"), ("DEFAULT_PROFILE", "Not Valid")):
            env = {**os.environ, PREFIX + name: value}
            result = subprocess.run(["python3", "-B", str(CODE / "capture-api.py")], env=env, capture_output=True,
                                    text=True, timeout=30, check=False)
            self.assert_names(result, name)


class XrdpAuthTests(unittest.TestCase):
    def test_only_the_user_with_the_staged_password_is_accepted(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w") as secret:
            secret.write("secret\n")
            secret.flush()
            common = {"RDP_USER": "owner", "RDP_SECRET_FILE": secret.name}
            self.assertEqual(run("endpoint/xrdp-auth", PAM_USER="owner", **common).returncode, 0)
            self.assertEqual(run("endpoint/xrdp-auth", PAM_USER="guest", **common).returncode, 1)
            secret.seek(0)
            secret.truncate()
            secret.write("other\n")
            secret.flush()
            self.assertEqual(run("endpoint/xrdp-auth", PAM_USER="owner", **common).returncode, 1)


class ReadmeTests(unittest.TestCase):
    def test_readme_lists_exactly_the_settings_the_code_reads(self):
        read = set()
        for path in CODE.rglob("*"):
            relative = path.relative_to(CODE)
            if not path.is_file() or relative.parts[0] == "test" or path.name in ("README.md", "LICENSE"):
                continue
            text = path.read_text()
            read |= set(re.findall(PREFIX + r"([A-Z][A-Z_]*[A-Z])\b", text))
            read |= set(re.findall(r"""(?:setting|home_path)\(\s*"([A-Z][A-Z_]*)\"""", text))
        documented = set(re.findall(r"^\| `" + PREFIX + r"([A-Z_]+)` \|", (CODE / "README.md").read_text(), re.M))
        self.assertEqual(sorted(read), sorted(documented))


if __name__ == "__main__":
    unittest.main()
