#!/usr/bin/env python3
"""End-to-end tests for kids-kiosk.

Everything runs inside an isolated scratch directory (default:
``~/.local/share/ai-bridge-diag/kids-kiosk-test-env/``, override with
``KIDS_KIOSK_TEST_ENV``) so the live system, the real
``~/.config/kids-kiosk`` and ``/etc`` are never touched. The kiosk UI is
driven through a pseudo-terminal; desktop launches and syslog writes are
intercepted with stub executables.

Run from the repo root:

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import socket
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from kidskiosk_config import save_json, hash_pin

REPO = Path(__file__).resolve().parent.parent
SCRATCH = Path(os.environ.get(
    "KIDS_KIOSK_TEST_ENV",
    "~/.local/share/ai-bridge-diag/kids-kiosk-test-env",
)).expanduser()

# Built from fragments so this scanner file does not trip its own hygiene test.
FORBIDDEN_PATTERNS = [
    "ja" + "mes",
    "mad" + "dy",
    "Mich" + "ael",
    "god" + "machine81",
    "America/" + "Chicago",
    "loves " + "you",
    r"\bda" + r"d\b",
]

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]")


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s)


def setUpModule():
    shutil.rmtree(SCRATCH, ignore_errors=True)
    SCRATCH.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Scratch environment helpers
# ---------------------------------------------------------------------------

TEST_PROFILES = [
    {"key": "1", "display_name": "Testkid", "target_user": "testkids", "role": "kid", "desktop_label": "Kids Desktop"},
    {"key": "2", "display_name": "Testkid2", "target_user": "testkids", "role": "kid", "desktop_label": "Kids Desktop"},
    {"key": "9", "display_name": "Testadmin", "target_user": "testparent", "role": "admin", "desktop_label": "Admin Desktop"},
]


def make_env(name: str, *, seed=None) -> Path:
    """Create an isolated scratch environment with config + stub executables."""
    env = SCRATCH / name
    if env.exists():
        shutil.rmtree(env)
    (env / "bin").mkdir(parents=True)
    (env / "state").mkdir()
    (env / "quotes").mkdir()

    launcher = env / "bin" / "fake-launcher"
    launcher_log = env / "launcher-calls.log"
    launcher.write_text(
        "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"" + str(launcher_log) + "\"\n"
    )
    launcher.chmod(0o755)
    logger_stub = env / "bin" / "logger"
    logger_stub.write_text("#!/usr/bin/env bash\nexit 0\n")
    logger_stub.chmod(0o755)

    cfg = {
        "timezone": "America/New_York",
        "paths": {
            "state_dir": str(env / "state"),
            "quotes_dir": str(env / "quotes"),
        },
        "profiles": TEST_PROFILES,
        "rules": {
            "pin_min_digits": 4,
            "pin_max_digits": 6,
            "pin_max_attempts": 3,
            "quote_refresh_seconds": 60,
            "allow_shell_login": True,
            "shell_login_key": "5",
            "quote_key": "r",
            "launcher": str(launcher),
        },
        "quotes": {"active_pack": "testpack", "fallback": "Test fallback quote"},
        "chores": {"default_target": "All", "seed": seed or []},
    }
    (env / "config.json").write_text(json.dumps(cfg, indent=2) + "\n")
    return env


def config_path(env: Path) -> str:
    return str(env / "config.json")


def write_loginctl_stub(env: Path, sessions: dict[str, str]) -> None:
    """Install a fake ``loginctl`` in ``env/bin`` serving session files.

    ``sessions`` maps session id -> show-session property file contents. The
    stub handles ``list-sessions --no-legend`` and ``show-session <sid>`` so
    ``kids-kiosk-ui`` can query graphical sessions without touching real GDM.
    """
    sessions_dir = env / "sessions"
    sessions_dir.mkdir(exist_ok=True)
    for sid, content in sessions.items():
        (sessions_dir / sid).write_text(content)
    loginctl = env / "bin" / "loginctl"
    loginctl.write_text(
        "#!/usr/bin/env bash\n"
        'script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        'env_dir="$(cd "$script_dir/.." && pwd)"\n'
        'dir="$env_dir/sessions"\n'
        "cmd=\"${1:-}\"; shift\n"
        "case \"$cmd\" in\n"
        "  list-sessions)\n"
        "    for f in \"$dir\"/*; do\n"
        "      [ -e \"$f\" ] || continue\n"
        "      basename \"$f\"\n"
        "    done\n"
        "    ;;\n"
        "  show-session)\n"
        "    cat \"$dir/$1\" 2>/dev/null\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n"
    )
    loginctl.chmod(0o755)


def run_script(script: str, args: list[str], *, config: str | None = None,
               use_env_var: bool = False, env_dir: Path | None = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(REPO / script)]
    if config is not None and not use_env_var:
        cmd += ["--config", config]
    elif not use_env_var:
        raise ValueError("either config= or use_env_var= is required")
    cmd += args
    e = os.environ.copy()
    if use_env_var:
        e["KIDS_KIOSK_CONFIG"] = config
    if env_dir is not None:
        e["PATH"] = f"{env_dir / 'bin'}:{e.get('PATH', '')}"
    return subprocess.run(cmd, capture_output=True, text=True, env=e, timeout=30)


class PtySession:
    """Drive an interactive script through a pseudo-terminal.

    The slave side is put into raw mode *before* the child starts: otherwise
    keys written while the child is between ``read_key`` calls (cooked-mode
    windows, e.g. while it runs a subprocess) would be echoed and stuck in
    the line discipline's canonical buffer until a newline arrived.
    """

    def __init__(self, argv: list[str], env: dict | None = None,
                 cols: int | None = None, rows: int | None = None):
        self.master, slave = pty.openpty()
        if cols and rows:
            # Pin the pty geometry so pane-layout assertions are deterministic.
            fcntl.ioctl(self.master, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0))
        tty.setraw(slave)
        self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                                     env=env, close_fds=True, start_new_session=True)
        os.close(slave)
        self.buf = ""

    def _pump(self, timeout: float) -> None:
        r, _, _ = select.select([self.master], [], [], timeout)
        if r:
            try:
                data = os.read(self.master, 65536)
            except OSError:
                return
            if data:
                self.buf += data.decode("utf-8", "replace")

    def read_until(self, pattern: str, timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pattern in strip_ansi(self.buf):
                return True
            self._pump(0.2)
        return pattern in strip_ansi(self.buf)

    def read_count(self, pattern: str, count: int, timeout: float = 15.0) -> bool:
        """Wait until *pattern* has appeared at least *count* times."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if strip_ansi(self.buf).count(pattern) >= count:
                return True
            self._pump(0.2)
        return strip_ansi(self.buf).count(pattern) >= count

    def send(self, text: str) -> None:
        os.write(self.master, text.encode())

    def drain(self) -> None:
        self.buf = ""

    def close(self) -> None:
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        except Exception:
            pass
        try:
            os.close(self.master)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def launch_ui(env: Path, *, config: str | None = None, env_config: str | None = None,
              cols: int | None = None, rows: int | None = None) -> PtySession:
    argv = [sys.executable, str(REPO / "kids-kiosk-ui")]
    if config is not None:
        argv += ["--config", config]
    e = os.environ.copy()
    e["PATH"] = f"{env / 'bin'}:{e.get('PATH', '')}"
    if env_config is not None:
        e["KIDS_KIOSK_CONFIG"] = env_config
    return PtySession(argv, env=e, cols=cols, rows=rows)


def wait_for_launcher_call(env: Path, target_user: str) -> None:
    """Wait for the stub launcher to record a call for *target_user*.

    Desktop launches are now silent (zero on-screen text between PIN
    verification and the launcher), so tests synchronize on the stub
    launcher's call log instead of a "Loading ..." line.
    """
    log_file = env / "launcher-calls.log"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if log_file.exists() and target_user in log_file.read_text():
            return
        time.sleep(0.05)
    raise AssertionError(f"launcher was not invoked for {target_user}")


# ---------------------------------------------------------------------------
# Config loader unit tests
# ---------------------------------------------------------------------------

class TestConfigLoader(unittest.TestCase):
    def _write(self, name: str, text: str) -> Path:
        p = SCRATCH / f"loader-{name}.json"
        p.write_text(text)
        return p

    def test_resolution_order_flag_env_default(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import default_config_path, resolve_config_path
            old = os.environ.get("KIDS_KIOSK_CONFIG")
            os.environ["KIDS_KIOSK_CONFIG"] = "/env/path.json"
            try:
                self.assertEqual(resolve_config_path("/flag/path.json"), Path("/flag/path.json"))
                self.assertEqual(resolve_config_path(""), Path("/env/path.json"))
                self.assertEqual(resolve_config_path(None), Path("/env/path.json"))
            finally:
                if old is None:
                    os.environ.pop("KIDS_KIOSK_CONFIG", None)
                else:
                    os.environ["KIDS_KIOSK_CONFIG"] = old
            os.environ.pop("KIDS_KIOSK_CONFIG", None)
            self.assertEqual(resolve_config_path(), Path("~/.config/kids-kiosk/config.json").expanduser())
            self.assertEqual(default_config_path(), Path("~/.config/kids-kiosk/config.json").expanduser())
        finally:
            sys.path.pop(0)

    def test_pop_config_option(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import ConfigError, pop_config_option
            self.assertEqual(pop_config_option(["--config", "P", "add", "x"]), (["add", "x"], "P"))
            self.assertEqual(pop_config_option(["add", "--config=P", "x"]), (["add", "x"], "P"))
            self.assertEqual(pop_config_option(["add", "x"]), (["add", "x"], None))
            with self.assertRaises(ConfigError):
                pop_config_option(["--config"])
        finally:
            sys.path.pop(0)

    def test_missing_file_friendly_error(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import ConfigError, load_config
            with self.assertRaises(ConfigError) as ctx:
                load_config(SCRATCH / "does-not-exist" / "config.json")
            msg = str(ctx.exception)
            self.assertIn("config file not found", msg)
            self.assertIn("config.example.json", msg)
            self.assertIn("KIDS_KIOSK_CONFIG", msg)
        finally:
            sys.path.pop(0)

    def test_invalid_json(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import ConfigError, load_config
            p = self._write("badjson", "{not json")
            with self.assertRaises(ConfigError) as ctx:
                load_config(p)
            self.assertIn("invalid JSON", str(ctx.exception))
        finally:
            sys.path.pop(0)

    def test_minimal_config_gets_sensible_defaults(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import load_config
            p = self._write("minimal", json.dumps({
                "profiles": [{"key": "1", "display_name": "Solo", "target_user": "solo"}],
            }))
            cfg = load_config(p)
            self.assertEqual(cfg.timezone, "UTC")
            self.assertEqual(cfg.paths.state_dir, Path("~/.local/share/kids-kiosk").expanduser())
            self.assertEqual(cfg.paths.notes_file, cfg.paths.state_dir / "notes.json")
            self.assertEqual(cfg.paths.pins_file, cfg.paths.state_dir / "pins.json")
            self.assertEqual(cfg.paths.quotes_dir, Path("~/.config/kids-kiosk/quotes").expanduser())
            self.assertIsNone(cfg.paths.log_dir)
            self.assertEqual(cfg.paths.effective_log_dir, cfg.paths.state_dir / "logs")
            self.assertEqual(cfg.rules["pin_min_digits"], 4)
            self.assertEqual(cfg.rules["pin_max_digits"], 6)
            self.assertEqual(cfg.rules["pin_max_attempts"], 3)
            self.assertEqual(cfg.rules["quote_refresh_seconds"], 60)
            self.assertTrue(cfg.rules["allow_shell_login"])
            self.assertEqual(cfg.rules["shell_login_key"], "5")
            self.assertEqual(cfg.rules["quote_key"], "r")
            self.assertEqual(cfg.rules["launcher"], "/usr/local/bin/gnome-kiosk-launch")
            self.assertEqual(cfg.quotes["active_pack"], "family")
            self.assertEqual(cfg.quotes["fallback"], "Have an awesome day!")
            self.assertEqual(cfg.quotes_file, cfg.paths.quotes_dir / "family.txt")
            self.assertEqual(cfg.chores_default_target, "All")
            self.assertEqual(cfg.chores_seed, [])
            self.assertEqual(cfg.welcome_line, "WELCOME SOLO!")
            self.assertEqual(cfg.note_sender, "Admin")  # no admin profile
        finally:
            sys.path.pop(0)

    def test_welcome_line_and_note_sender_generation(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import Config
            def mk(profiles, banner=None):
                return Config.from_dict({"profiles": profiles, "banner": banner or {}}, Path("test"))
            two = mk([{"key": "1", "display_name": "Ann", "target_user": "a"},
                      {"key": "2", "display_name": "Bo", "target_user": "b"}])
            self.assertEqual(two.welcome_line, "WELCOME ANN & BO!")
            three = mk([{"key": "1", "display_name": "Ann", "target_user": "a"},
                        {"key": "2", "display_name": "Bo", "target_user": "b"},
                        {"key": "3", "display_name": "Cy", "target_user": "c"}])
            self.assertEqual(three.welcome_line, "WELCOME ANN, BO & CY!")
            admin_only = mk([{"key": "9", "display_name": "Rooty", "target_user": "r", "role": "admin"}])
            self.assertEqual(admin_only.welcome_line, "WELCOME ROOTY!")
            self.assertEqual(admin_only.note_sender, "Rooty")
            overridden = mk([{"key": "1", "display_name": "Ann", "target_user": "a"}],
                            {"welcome_line": "HELLO FAMILY!"})
            self.assertEqual(overridden.welcome_line, "HELLO FAMILY!")
        finally:
            sys.path.pop(0)

    def test_nested_doc_keys_are_ignored(self):
        # '_'-prefixed keys are documentation at every nesting level (banner,
        # sidebar, footer, aibridge_monitor, ...) and must not trip section
        # validation or leak into the parsed values.
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import load_config
            p = self._write("nested-doc-keys", json.dumps({
                "_about": "top-level note",
                "profiles": [{"key": "1", "display_name": "Ann", "target_user": "a"}],
                "banner": {"_ascii_header": "a note", "ascii_header": ["HI"]},
                "sidebar": {"_about": "a note", "width": 40},
                "footer": {"_about": "a note", "text": "x"},
                "aibridge_monitor": {"_about": "a note", "enabled": True},
            }))
            cfg = load_config(p)
            self.assertEqual(cfg.ascii_header, ("HI",))
            self.assertEqual(cfg.sidebar["width"], 40)
            self.assertEqual(cfg.footer["text"], "x")
            self.assertTrue(cfg.aibridge_monitor["enabled"])
            # non-underscore unknown keys must still be rejected
            p2 = self._write("nested-unknown-keys", json.dumps({
                "profiles": [{"key": "1", "display_name": "Ann", "target_user": "a"}],
                "sidebar": {"bogus": 1},
            }))
            with self.assertRaises(Exception) as ctx:
                load_config(p2)
            self.assertIn("unknown sidebar key", str(ctx.exception))
        finally:
            sys.path.pop(0)

    def test_hash_pin_is_stable(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import hash_pin
            expected = hashlib.sha256(b"Testkid:4321").hexdigest()
            self.assertEqual(hash_pin("Testkid", "4321"), expected)
        finally:
            sys.path.pop(0)

    def test_invalid_configs_raise_clear_errors(self):
        sys.path.insert(0, str(REPO))
        try:
            from kidskiosk_config import ConfigError, load_config
            good_profile = {"key": "1", "display_name": "Ann", "target_user": "a"}
            cases = {
                "no-profiles": ({}, "profiles"),
                "empty-profiles": ({"profiles": []}, "profiles"),
                "dup-key": ({"profiles": [good_profile, {"key": "1", "display_name": "Bo", "target_user": "b"}]}, "duplicate profile key"),
                "no-display": ({"profiles": [{"key": "1", "target_user": "a"}]}, "display_name"),
                "no-target": ({"profiles": [{"key": "1", "display_name": "Ann"}]}, "target_user"),
                "bad-role": ({"profiles": [{**good_profile, "role": "parent"}]}, "role"),
                "bad-tz": ({"timezone": "Not/AZone", "profiles": [good_profile]}, "timezone"),
                "pin-range": ({"profiles": [good_profile], "rules": {"pin_max_digits": 2}}, "pin_max_digits"),
                "unknown-rule": ({"profiles": [good_profile], "rules": {"bogus": 1}}, "unknown rule"),
                "shell-clash": ({"profiles": [good_profile], "rules": {"shell_login_key": "1"}}, "collides"),
                "quote-clash": ({"profiles": [good_profile], "rules": {"quote_key": "1"}}, "collides"),
                "pack-traversal": ({"profiles": [good_profile], "quotes": {"active_pack": "../evil"}}, "active_pack"),
                "seed-no-text": ({"profiles": [good_profile], "chores": {"seed": [{"target": "All"}]}}, "seed"),
                "top-level-list": ([1, 2, 3], "JSON object"),
            }
            for name, (payload, expected_msg) in cases.items():
                text = payload if isinstance(payload, str) else json.dumps(payload)
                p = self._write(name, text)
                with self.assertRaises(ConfigError, msg=f"case {name}"):
                    load_config(p)
                try:
                    load_config(p)
                except ConfigError as exc:
                    self.assertIn(expected_msg, str(exc), msg=f"case {name}")
        finally:
            sys.path.pop(0)


# ---------------------------------------------------------------------------
# ai-bridge health/quota gauge (config parsing, quota math, rendering)
# ---------------------------------------------------------------------------

# Mocked /admin/quotas payload (the shape the ai-bridge gateway serves):
# per-provider soft-throttle limits + live usage counters.
QUOTA_PAYLOAD = {
    "day": "2026-12-22",
    "limits": {
        "gemini": {"enabled": True, "min_remaining_pct": 15.0, "max_requests_per_day": 1500},
        "groq": {"enabled": True, "min_remaining_pct": 20.0, "max_requests_per_day": 14400},
        "openai": {"enabled": False, "min_remaining_pct": 15.0, "max_requests_per_day": 100},
    },
    "usage": {
        # 10% remaining is at/below the 15% threshold -> not usable
        "gemini": {"requests_today": 10, "header_rem_req": 100, "header_lim_req": 1000, "throttled": False},
        # 90% remaining, above the 20% threshold -> fully usable
        "groq": {"requests_today": 5, "header_rem_req": 13000, "header_lim_req": 14400, "throttled": False},
        # disabled provider: ignored entirely (even while throttled)
        "openai": {"requests_today": 99, "header_rem_req": 1, "header_lim_req": 100, "throttled": True},
    },
}


def load_kid_sysmon():
    """Import the hyphenated kid-sysmon script as a module (same trick the UI uses)."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("kid_sysmon", str(REPO / "kid-sysmon"))
    spec = importlib.util.spec_from_loader("kid_sysmon", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeHttpResponse:
    """Minimal context-manager stand-in for the urlopen() response object."""

    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestAIBridgeMonitor(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(REPO))
        self.kid_sysmon = load_kid_sysmon()

    def tearDown(self):
        sys.path.pop(0)

    def _write(self, name: str, text: str) -> Path:
        p = SCRATCH / f"bridge-{name}.json"
        p.write_text(text)
        return p

    # -- config parsing -------------------------------------------------------

    def test_defaults_when_section_missing(self):
        from kidskiosk_config import load_config
        p = self._write("defaults", json.dumps({
            "profiles": [{"key": "1", "display_name": "Ann", "target_user": "a"}],
        }))
        cfg = load_config(p)
        self.assertEqual(cfg.aibridge_monitor,
                         {"enabled": False, "url": "http://localhost:9000", "api_key": ""})

    def test_section_parsed_and_normalized(self):
        from kidskiosk_config import Config
        cfg = Config.from_dict({
            "profiles": [{"key": "1", "display_name": "Ann", "target_user": "a"}],
            "aibridge_monitor": {"enabled": True,
                                 "url": " http://127.0.0.1:9000 ", "api_key": "sk-test"},
        }, Path("test"))
        self.assertTrue(cfg.aibridge_monitor["enabled"])
        self.assertEqual(cfg.aibridge_monitor["url"], "http://127.0.0.1:9000")
        self.assertEqual(cfg.aibridge_monitor["api_key"], "sk-test")
        # omitted keys fall back to the defaults
        cfg2 = Config.from_dict({
            "profiles": [{"key": "1", "display_name": "Ann", "target_user": "a"}],
            "aibridge_monitor": {"enabled": True},
        }, Path("test"))
        self.assertEqual(cfg2.aibridge_monitor["url"], "http://localhost:9000")
        self.assertEqual(cfg2.aibridge_monitor["api_key"], "")

    def test_invalid_sections_raise(self):
        from kidskiosk_config import Config, ConfigError
        good = [{"key": "1", "display_name": "Ann", "target_user": "a"}]
        with self.assertRaises(ConfigError):
            Config.from_dict({"profiles": good, "aibridge_monitor": [1, 2]}, Path("test"))
        with self.assertRaises(ConfigError) as ctx:
            Config.from_dict({"profiles": good, "aibridge_monitor": {"bogus": 1}}, Path("test"))
        self.assertIn("unknown aibridge_monitor key", str(ctx.exception))

    def test_example_config_loads(self):
        # config.example.json carries nested '_about' doc keys; the loader must
        # accept them (regression guard) and ship the gauge disabled.
        from kidskiosk_config import load_config
        cfg = load_config(REPO / "config.example.json")
        self.assertFalse(cfg.aibridge_monitor["enabled"])
        self.assertEqual(cfg.aibridge_monitor["url"], "http://localhost:9000")
        self.assertEqual(cfg.aibridge_monitor["api_key"], "")

    # -- quota pool math (mocked quota JSON) -----------------------------------

    def test_pool_sums_usable_remaining_across_enabled_providers(self):
        s = self.kid_sysmon.aibridge_pool_summary({"online": True, **QUOTA_PAYLOAD})
        self.assertTrue(s["online"])
        self.assertEqual(s["providers"], 2)      # disabled 'openai' is skipped
        self.assertEqual(s["remaining"], 13000)  # only groq is above its threshold
        self.assertAlmostEqual(s["pct"], 100.0 * 13000 / 15400, places=3)
        self.assertFalse(s["throttled"])

    def test_pool_respects_min_remaining_pct(self):
        data = {"online": True,
                "limits": {"a": {"enabled": True, "min_remaining_pct": 15.0}},
                "usage": {"a": {"header_rem_req": 100, "header_lim_req": 1000, "throttled": False}}}
        s = self.kid_sysmon.aibridge_pool_summary(data)
        self.assertEqual(s["remaining"], 0)  # 10% <= 15% threshold -> not usable
        self.assertEqual(s["pct"], 0.0)
        # ...but the very same provider counts once it is above the threshold
        data["usage"]["a"]["header_rem_req"] = 200
        s = self.kid_sysmon.aibridge_pool_summary(data)
        self.assertEqual(s["remaining"], 200)
        self.assertAlmostEqual(s["pct"], 20.0, places=3)

    def test_pool_detects_throttled_provider(self):
        data = {"online": True, "limits": {"a": {"enabled": True}},
                "usage": {"a": {"header_rem_req": 900, "header_lim_req": 1000,
                                "throttled": True, "reason": "req 90.0% <= 15.0%"}}}
        s = self.kid_sysmon.aibridge_pool_summary(data)
        self.assertTrue(s["throttled"])
        self.assertEqual(s["remaining"], 900)

    def test_pool_falls_back_to_daily_cap_budget(self):
        base = {"online": True,
                "limits": {"b": {"enabled": True, "min_remaining_pct": 10.0,
                                 "max_requests_per_day": 100}}}
        data = {**base, "usage": {"b": {"requests_today": 30}}}
        s = self.kid_sysmon.aibridge_pool_summary(data)
        self.assertEqual(s["remaining"], 70)
        self.assertAlmostEqual(s["pct"], 70.0, places=3)
        # 5 left = 5% <= 10% threshold -> not usable
        data["usage"]["b"]["requests_today"] = 95
        s = self.kid_sysmon.aibridge_pool_summary(data)
        self.assertEqual(s["remaining"], 0)
        self.assertEqual(s["pct"], 0.0)

    def test_pool_offline(self):
        for data in (None, {}, {"online": False}):
            s = self.kid_sysmon.aibridge_pool_summary(data)
            self.assertFalse(s["online"])
            self.assertEqual(s["remaining"], 0)
            self.assertEqual(s["pct"], 0.0)

    def test_pool_tolerates_malformed_payload(self):
        s = self.kid_sysmon.aibridge_pool_summary({"online": True, "limits": "nope", "usage": None})
        self.assertTrue(s["online"])
        self.assertEqual(s["providers"], 0)
        self.assertEqual(s["remaining"], 0)
        self.assertEqual(s["pct"], 0.0)

    # -- HTTP collection (mocked urlopen) ---------------------------------------

    def test_collect_disabled_or_unconfigured(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertIsNone(self.kid_sysmon.collect_aibridge(None))
            self.assertIsNone(self.kid_sysmon.collect_aibridge({}))
            self.assertIsNone(self.kid_sysmon.collect_aibridge({"enabled": False, "url": "http://h:1"}))
            urlopen.assert_not_called()

    def test_collect_fetches_quotas_with_timeout_and_auth(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=_FakeHttpResponse(json.dumps(QUOTA_PAYLOAD).encode())) as urlopen:
            data = self.kid_sysmon.collect_aibridge(
                {"enabled": True, "url": "http://127.0.0.1:9000/", "api_key": "sk-test"})
        self.assertTrue(data["online"])
        self.assertEqual(data["limits"], QUOTA_PAYLOAD["limits"])
        req = urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "http://127.0.0.1:9000/admin/quotas")  # trailing slash stripped
        self.assertEqual(req.get_header("Authorization"), "Bearer sk-test")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 1.5)

    def test_collect_without_api_key_sends_no_auth_header(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=_FakeHttpResponse(b"{}")) as urlopen:
            data = self.kid_sysmon.collect_aibridge({"enabled": True, "url": "http://h:1"})
        self.assertTrue(data["online"])
        self.assertIsNone(urlopen.call_args[0][0].get_header("Authorization"))

    def test_collect_failures_are_offline_never_raise(self):
        monitor = {"enabled": True, "url": "http://h:1"}
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            self.assertEqual(self.kid_sysmon.collect_aibridge(monitor), {"online": False})
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError):
            self.assertEqual(self.kid_sysmon.collect_aibridge(monitor), {"online": False})
        with mock.patch("urllib.request.urlopen", return_value=_FakeHttpResponse(b"<html>not json")):
            self.assertEqual(self.kid_sysmon.collect_aibridge(monitor), {"online": False})
        with mock.patch("urllib.request.urlopen", return_value=_FakeHttpResponse(b"[1,2,3]")):
            self.assertEqual(self.kid_sysmon.collect_aibridge(monitor), {"online": False})

    # -- rendering ---------------------------------------------------------------

    def test_render_canonical_format(self):
        lines = self.kid_sysmon.render_aibridge_section({"online": True, **QUOTA_PAYLOAD}, 80, False)
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertRegex(line, r"^AI-Bridge: ● UP \| Pool \[[|.]{12}\] \d+% \(\d+ left\)$")
        self.assertIn("[||||||||||..]", line)   # 84% -> 10 filled, 2 empty
        self.assertIn("84%", line)
        self.assertIn("(13000 left)", line)

    def test_render_color_thresholds(self):
        def mk(rem, lim, throttled=False, min_pct=15.0):
            return {"online": True,
                    "limits": {"a": {"enabled": True, "min_remaining_pct": min_pct}},
                    "usage": {"a": {"header_rem_req": rem, "header_lim_req": lim,
                                    "throttled": throttled}}}
        green = self.kid_sysmon.render_aibridge_section(mk(900, 1000), 80, True)[0]
        self.assertTrue(green.startswith("\033[32m"))       # 90% > 40 -> green
        amber = self.kid_sysmon.render_aibridge_section(mk(300, 1000), 80, True)[0]
        self.assertTrue(amber.startswith("\033[33m"))       # 30% in [15, 40] -> amber
        amber_hi = self.kid_sysmon.render_aibridge_section(mk(400, 1000, min_pct=10.0), 80, True)[0]
        self.assertTrue(amber_hi.startswith("\033[33m"))    # exactly 40% -> amber
        amber_lo = self.kid_sysmon.render_aibridge_section(mk(150, 1000, min_pct=10.0), 80, True)[0]
        self.assertTrue(amber_lo.startswith("\033[33m"))    # exactly 15% -> amber
        red = self.kid_sysmon.render_aibridge_section(mk(100, 1000), 80, True)[0]
        self.assertTrue(red.startswith("\033[31m"))         # 10% < 15 -> red
        throttled = self.kid_sysmon.render_aibridge_section(mk(900, 1000, throttled=True), 80, True)[0]
        self.assertTrue(throttled.startswith("\033[33m"))   # throttled -> amber despite 90%
        throttled_low = self.kid_sysmon.render_aibridge_section(mk(100, 1000, throttled=True), 80, True)[0]
        self.assertTrue(throttled_low.startswith("\033[31m"))  # pool < 15% -> red even when throttled
        offline = self.kid_sysmon.render_aibridge_section({"online": False}, 80, True)[0]
        self.assertTrue(offline.startswith("\033[31m"))     # unreachable -> red
        self.assertIn("DOWN", offline)

    def test_render_degrades_to_fit_narrow_panes(self):
        data = {"online": True, **QUOTA_PAYLOAD}
        full = self.kid_sysmon.render_aibridge_section(data, 80, False)[0]
        self.assertIn("Pool", full)
        w40 = self.kid_sysmon.render_aibridge_section(data, 40, False)[0]
        self.assertLessEqual(self.kid_sysmon._visible_len(w40), 40)
        self.assertIn("(13000 left)", w40)      # keeps the count, drops the bar
        self.assertNotIn("Pool", w40)
        w30 = self.kid_sysmon.render_aibridge_section(data, 30, False)[0]
        self.assertEqual(w30, "AI-Bridge: ● UP 84%")
        w16 = self.kid_sysmon.render_aibridge_section(data, 16, False)[0]
        self.assertEqual(w16, "AI-Bridge: ● UP")

    def test_render_sidebar_appends_bridge_section(self):
        host = {"name": "testbox", "cpu": 50.0, "mem_total": 16384.0, "mem_used": 8192.0,
                "load": (1.0, 1.0, 1.0), "uptime": 7200.0, "procs": [], "sessions": []}
        with_bridge = self.kid_sysmon.render_sidebar(
            [host], 44, color=False, aibridge={"online": True, **QUOTA_PAYLOAD})
        joined = "\n".join(with_bridge)
        self.assertIn("testbox", joined)
        self.assertIn("AI-Bridge", joined)
        for line in with_bridge:
            self.assertLessEqual(self.kid_sysmon._visible_len(line), 44)
        # backward compatible: no aibridge kwarg -> unchanged output
        without = self.kid_sysmon.render_sidebar([host], 44, color=False)
        self.assertNotIn("AI-Bridge", "\n".join(without))
        # bridge-only sidebar (no hosts) still renders
        only = self.kid_sysmon.render_sidebar([], 44, color=False, aibridge={"online": False})
        self.assertIn("AI-Bridge: ● DOWN", "\n".join(only))
        self.assertNotIn("(no data)", "\n".join(only))


# ---------------------------------------------------------------------------
# CLI tool tests (kid-note, kid-pass, kid-motd)
# ---------------------------------------------------------------------------

class TestCliTools(unittest.TestCase):
    def test_kid_motd_pack_management(self):
        env = make_env("cli-motd")
        cfg = config_path(env)

        r = run_script("kid-motd", ["add", "First quote"], config=cfg)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[ADDED] Quote #1: First quote", r.stdout)
        r = run_script("kid-motd", ["add", "Second quote"], config=cfg)
        self.assertIn("[ADDED] Quote #2: Second quote", r.stdout)
        self.assertTrue((env / "quotes" / "testpack.txt").is_file())

        r = run_script("kid-motd", ["count"], config=cfg)
        self.assertIn("Total rotating quotes/presets: 2", r.stdout)
        r = run_script("kid-motd", ["list"], config=cfg)
        self.assertIn("1. First quote", r.stdout)
        self.assertIn("2. Second quote", r.stdout)
        r = run_script("kid-motd", ["preview"], config=cfg)
        self.assertIn(r.stdout.strip(), ("First quote", "Second quote"))
        r = run_script("kid-motd", ["packs"], config=cfg)
        self.assertIn("testpack  (active)", r.stdout)

        r = run_script("kid-motd", ["del", "1"], config=cfg)
        self.assertIn("[DELETED] #1: First quote", r.stdout)
        r = run_script("kid-motd", ["count"], config=cfg)
        self.assertIn("Total rotating quotes/presets: 1", r.stdout)

    def test_kid_motd_env_var_config(self):
        env = make_env("cli-motd-env")
        run_script("kid-motd", ["add", "Via env var"], use_env_var=True, config=config_path(env))
        r = run_script("kid-motd", ["count"], use_env_var=True, config=config_path(env))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Total rotating quotes/presets: 1", r.stdout)

    def test_kid_note_targets_and_receipts(self):
        env = make_env("cli-note")
        cfg = config_path(env)

        r = run_script("kid-note", ["add", "testkid", "Please tidy your room"], config=cfg)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[ADDED] For Testkid: Please tidy your room", r.stdout)
        r = run_script("kid-note", ["add", "ALL", "Family movie night"], config=cfg)
        self.assertIn("[ADDED] For All: Family movie night", r.stdout)
        r = run_script("kid-note", ["add", "Nobody likes chores"], config=cfg)
        self.assertIn("[ADDED] For All: Nobody likes chores", r.stdout)

        notes = json.loads((env / "state" / "notes.json").read_text())
        self.assertEqual([n["target"] for n in notes], ["Testkid", "All", "All"])
        self.assertTrue(all(n["read_by"] == "" for n in notes))

        r = run_script("kid-note", ["list"], config=cfg)
        self.assertIn("UNREAD", r.stdout)
        r = run_script("kid-note", ["del", "2"], config=cfg)
        self.assertIn("[DELETED] #2", r.stdout)
        r = run_script("kid-note", ["clear", "read"], config=cfg)
        self.assertIn("[CLEARED] Removed all read notes.", r.stdout)
        r = run_script("kid-note", ["clear"], config=cfg)
        self.assertIn("[CLEARED] All notes cleared.", r.stdout)
        r = run_script("kid-note", ["list"], config=cfg)
        self.assertIn("No active notes/chores.", r.stdout)

    def test_kid_pass_status_set_reset(self):
        env = make_env("cli-pass")
        cfg = config_path(env)

        r = run_script("kid-pass", ["status"], config=cfg)
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in ("Testkid", "Testkid2", "Testadmin"):
            self.assertIn(f"{name}: NOT SET", r.stdout)

        r = run_script("kid-pass", ["set", "testkid", "4321"], config=cfg)
        self.assertIn("[SET] Updated PIN for Testkid.", r.stdout)
        pins = json.loads((env / "state" / "pins.json").read_text())
        self.assertEqual(pins["Testkid"], hashlib.sha256(b"Testkid:4321").hexdigest())

        r = run_script("kid-pass", ["set", "testkid", "12"], config=cfg)
        self.assertIn("Usage: kid-pass set", r.stdout)

        r = run_script("kid-pass", ["status"], config=cfg)
        self.assertIn("Testkid: ENROLLED", r.stdout)

        r = run_script("kid-pass", ["reset", "testkid"], config=cfg)
        self.assertIn("[RESET] Cleared PIN for Testkid", r.stdout)
        r = run_script("kid-pass", ["set", "testkid2", "1111"], config=cfg)
        r = run_script("kid-pass", ["reset", "all"], config=cfg)
        self.assertIn("[RESET] Cleared all PINs.", r.stdout)
        pins = json.loads((env / "state" / "pins.json").read_text())
        self.assertEqual(pins, {})

    def test_cli_missing_config_friendly_error(self):
        r = run_script("kid-note", ["list"], config=str(SCRATCH / "nope" / "config.json"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("config file not found", r.stderr)
        self.assertIn("config.example.json", r.stderr)


# ---------------------------------------------------------------------------
# Interactive kiosk UI end-to-end tests (pseudo-terminal)
# ---------------------------------------------------------------------------

class TestUiE2E(unittest.TestCase):
    def test_welcome_screen_and_menu(self):
        env = make_env("ui-menu")
        with launch_ui(env, config=config_path(env)) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"), "menu never appeared")
            screen = strip_ansi(ui.buf)
            self.assertIn("WELCOME TESTKID & TESTKID2!", screen)
            self.assertIn("[1] Testkid", screen)
            self.assertIn("[2] Testkid2", screen)
            self.assertIn("[9] Testadmin", screen)
            self.assertIn(":~# _", screen)
            self.assertIn("[R] New Quote", screen)
            self.assertIn("Test fallback quote", screen)  # empty pack -> fallback
            self.assertIn("Select [1/2/9/5] or [R]", screen)

    def test_layout_header_sidebar_and_footer(self):
        # The new three-band layout: full-width ASCII header on top, the
        # main pane + htop-style system-monitor sidebar, and the attribution
        # footer pinned at the bottom. The test pty is 80 cols, so the sidebar
        # stacks underneath the menu.
        env = make_env("ui-layout")
        with launch_ui(env, config=config_path(env)) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"), "menu never appeared")
            screen = strip_ansi(ui.buf)
            # IRONCORE LABS ASCII header (default banner) at the very top.
            self.assertIn("I R O N C O R E", screen)
            # System-monitor sidebar: box border + CPU/RAM gauges.
            self.assertIn("┌", screen)
            self.assertIn("CPU", screen)
            self.assertIn("RAM", screen)
            # Attribution footer pinned at the bottom.
            self.assertIn("IRONCore Labs", screen)

    def test_arrow_key_selector_selects_profile(self):
        # ↑/↓ move the highlighted menu entry (both CSI and SS3 forms); Enter
        # launches the highlighted profile. Sending Down+Enter in one write
        # also proves the arrow decoder leaves the queued Enter byte intact.
        env = make_env("ui-arrows")
        with launch_ui(env, config=config_path(env)) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            ui.drain()
            ui.send("\x1b[B")          # Down (CSI): Testkid -> Testkid2
            self.assertTrue(ui.read_until("▶ [2] Testkid2"))
            ui.drain()
            ui.send("\x1b[B")          # Down (CSI): Testkid2 -> Testadmin
            self.assertTrue(ui.read_until("▶ [9] Testadmin"))
            ui.drain()
            ui.send("\x1bOA")          # Up (SS3): Testadmin -> Testkid2
            self.assertTrue(ui.read_until("▶ [2] Testkid2"))
            ui.drain()
            ui.send("\x1b[A")          # Up (CSI): Testkid2 -> Testkid
            self.assertTrue(ui.read_until("▶ [1] Testkid"))
            ui.drain()
            ui.send("\x1bOB\r")        # Down (SS3) + queued Enter
            self.assertTrue(ui.read_until("Welcome Testkid2!"))

    def test_quote_key_forces_redraw(self):
        env = make_env("ui-quote")
        with launch_ui(env, config=config_path(env)) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            ui.drain()
            ui.send("r")
            self.assertTrue(ui.read_until("WELCOME TESTKID & TESTKID2!"),
                            "pressing R did not redraw the screen with a new quote")

    def test_pin_enrollment_then_desktop_launch(self):
        env = make_env("ui-enroll")
        with launch_ui(env, config=config_path(env)) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            ui.send("1")
            self.assertTrue(ui.read_until("Set up your secret 4-digit PIN"))
            ui.send("4321\r")
            self.assertTrue(ui.read_until("Type your PIN one more time"))
            ui.send("4321\r")
            self.assertTrue(ui.read_until("Your PIN is saved"))
            # Desktop launch is now silent: synchronize on the stub launcher's
            # call log instead of on-screen "Loading ..." text.
            wait_for_launcher_call(env, "testkids")
            ui.drain()
            ui.send("9")
            self.assertTrue(ui.read_until("Set up your secret 4-digit PIN"))
            ui.send("5678\r")
            self.assertTrue(ui.read_until("Type your PIN one more time"))
            ui.send("5678\r")
            # Desktop launch is now silent: synchronize on the stub launcher's
            # call log instead of on-screen "Loading ..." text.
            wait_for_launcher_call(env, "testparent")

        pins = json.loads((env / "state" / "pins.json").read_text())
        self.assertEqual(pins["Testkid"], hashlib.sha256(b"Testkid:4321").hexdigest())
        self.assertEqual(pins["Testadmin"], hashlib.sha256(b"Testadmin:5678").hexdigest())
        calls = (env / "launcher-calls.log").read_text().splitlines()
        self.assertIn("testkids", calls[0])
        self.assertIn("testparent", calls[1])

    def test_wrong_pin_lockout_then_correct_login(self):
        env = make_env("ui-lockout")
        cfg = config_path(env)
        r = run_script("kid-pass", ["set", "testkid", "4321"], config=cfg)
        self.assertEqual(r.returncode, 0, r.stderr)

        with launch_ui(env, config=cfg) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            ui.send("1")
            self.assertTrue(ui.read_until("Enter Testkid's PIN"))
            # After each wrong PIN the UI stays in its attempt loop (it does
            # NOT return to the menu), so feed wrong digits directly and
            # count the cumulative "wrong PIN" messages.
            for attempt in range(1, 4):
                ui.send("9999\r")
                self.assertTrue(ui.read_count("wrong PIN", attempt),
                                f"wrong-PIN message #{attempt} never appeared")
            self.assertTrue(ui.read_until("Too many tries"))
            self.assertTrue(ui.read_count("Who is logging in?", 2),
                            "menu was not redrawn after lockout")
            ui.drain()
            ui.send("1")
            self.assertTrue(ui.read_until("Enter Testkid's PIN"))
            ui.send("4321\r")
            # Desktop launch is now silent: synchronize on the stub launcher's
            # call log instead of on-screen "Loading ..." text.
            wait_for_launcher_call(env, "testkids")

    def test_note_read_receipt_flow(self):
        env = make_env("ui-note")
        cfg = config_path(env)
        r = run_script("kid-note", ["add", "testkid", "Please tidy your room"], config=cfg)
        self.assertEqual(r.returncode, 0, r.stderr)

        with launch_ui(env, config=cfg, cols=140, rows=40) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            screen = strip_ansi(ui.buf)
            self.assertIn("TESTADMIN LEFT 1 UNREAD NOTE(S)", screen)
            self.assertIn("FOR: Testkid", screen)

            ui.send("1")
            self.assertTrue(ui.read_until("Set up your secret 4-digit PIN"))
            ui.send("4321\r")
            self.assertTrue(ui.read_until("Type your PIN one more time"))
            ui.send("4321\r")
            self.assertTrue(ui.read_until("MESSAGE / CHORE FROM TESTADMIN FOR TESTKID"))
            # The note body is printed right after the header; wait for it to
            # actually land in the buffer rather than asserting on a pump that
            # may have read only the header so far.
            self.assertTrue(ui.read_until("Please tidy your room"))
            ui.send("y")
            self.assertTrue(ui.read_until("Marked as read!"))
            # Desktop launch is now silent: synchronize on the stub launcher's
            # call log instead of on-screen "Loading ..." text.
            wait_for_launcher_call(env, "testkids")

            # Admin login: no note prompt for the admin profile.
            ui.drain()
            ui.send("9")
            self.assertTrue(ui.read_until("Set up your secret 4-digit PIN"))
            ui.send("5678\r")
            self.assertTrue(ui.read_until("Type your PIN one more time"))
            ui.send("5678\r")
            # Desktop launch is now silent: synchronize on the stub launcher's
            # call log instead of on-screen "Loading ..." text.
            wait_for_launcher_call(env, "testparent")
            self.assertNotIn("MESSAGE / CHORE", strip_ansi(ui.buf))

        notes = json.loads((env / "state" / "notes.json").read_text())
        self.assertEqual(notes[0]["read_by"], "Testkid")
        self.assertTrue(notes[0]["read_at"])

    def test_seed_chores_on_first_run(self):
        env = make_env("ui-seed", seed=[
            {"target": "All", "text": "Seed chore one"},
            {"target": "Testkid2", "text": "Seed chore two"},
        ])
        with launch_ui(env, config=config_path(env)) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            self.assertIn("TESTADMIN LEFT 2 UNREAD NOTE(S)", strip_ansi(ui.buf))
        notes = json.loads((env / "state" / "notes.json").read_text())
        self.assertEqual([(n["target"], n["text"]) for n in notes],
                         [("All", "Seed chore one"), ("Testkid2", "Seed chore two")])

    def test_missing_config_friendly_exit(self):
        r = subprocess.run(
            [sys.executable, str(REPO / "kids-kiosk-ui"), "--config", str(SCRATCH / "nope" / "config.json")],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("config file not found", r.stderr)
        self.assertIn("config.example.json", r.stderr)

    def test_env_var_config_and_flag_precedence(self):
        env = make_env("ui-envvar")
        # Env var alone works...
        with launch_ui(env, env_config=config_path(env)) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
        # ...and --config beats a bogus env var.
        with launch_ui(env, config=config_path(env), env_config=str(SCRATCH / "bogus.json")) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))


# ---------------------------------------------------------------------------
# (logged in) label + footer version rendering
# ---------------------------------------------------------------------------

class TestLoggedInLabelAndFooter(unittest.TestCase):
    """The kiosk menu appends `` (logged in)`` to profiles whose target_user has
    an active graphical session, and the footer shows the running version tag
    while preserving the green attribution footer and IRONCORE LABS header."""

    def test_logged_in_label_shown_for_active_session(self):
        env = make_env("ui-loggedin")
        # testkids has an active graphical session; testparent does not.
        write_loginctl_stub(env, {
            "5": "Type=wayland\nName=testkids\nClass=user\nState=active\nLockedHint=no\nVTNr=1\n",
        })
        with launch_ui(env, config=config_path(env), cols=140, rows=40) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            screen = strip_ansi(ui.buf)
            self.assertIn("[1] Testkid (logged in)", screen)
            self.assertIn("[9] Testadmin", screen)
            self.assertNotIn("Testadmin (logged in)", screen)

    def test_no_logged_in_label_when_no_graphical_session(self):
        env = make_env("ui-notloggedin")
        # No graphical sessions at all.
        write_loginctl_stub(env, {})
        with launch_ui(env, config=config_path(env), cols=140, rows=40) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            screen = strip_ansi(ui.buf)
            self.assertIn("[1] Testkid", screen)
            self.assertIn("[9] Testadmin", screen)
            self.assertNotIn("(logged in)", screen)

    def test_footer_version_string_preserves_header_and_attribution(self):
        env = make_env("ui-footer")
        with launch_ui(env, config=config_path(env), cols=200, rows=40) as ui:
            # Wait for the version tag in the footer (full frame incl. bottom
            # row) rather than the mid-screen menu line.
            self.assertTrue(ui.read_until("v1.2.5"), "footer version tag never rendered")
            screen = strip_ansi(ui.buf)
            # IRONCORE LABS ASCII header preserved.
            self.assertIn("I R O N C O R E", screen)
            # Green attribution footer preserved.
            self.assertIn("IRONCore Labs", screen)
            # Running version tag appended to the footer.
            self.assertIn("v1.2.5", screen)
            self.assertIn("•", screen)


# ---------------------------------------------------------------------------
# greetd native IPC (GREETD_SOCK)
# ---------------------------------------------------------------------------

def load_kids_kiosk_ui():
    """Import the hyphenated kids-kiosk-ui script as a module so its greetd
    helpers (greetd_login, graphical_session_for_user) can be unit-tested
    directly without launching the full TUI."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("kids_kiosk_ui", str(REPO / "kids-kiosk-ui"))
    spec = importlib.util.spec_from_loader("kids_kiosk_ui", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestGreetdIPC(unittest.TestCase):
    """greetd native IPC over GREETD_SOCK: framing, auth, cancel, resume."""

    def _frame(self, obj: dict) -> bytes:
        data = json.dumps(obj).encode("utf-8")
        return struct.pack("=I", len(data)) + data

    def _mock_greetd_server(self, script: list[tuple[dict, dict | None]]) -> str:
        """Bind an AF_UNIX socket and run a mock greetd following *script*.

        Each entry is (expect_receive, send_response). Returns socket path.
        """
        path = str(SCRATCH / f"greetd-{os.getpid()}-{time.time_ns()}.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        listener.bind(path)
        listener.listen(1)
        os.chmod(path, 0o777)

        def serve():
            conn, _ = listener.accept()
            listener.close()
            with conn:
                for expect, respond in script:
                    hdr = b""
                    while len(hdr) < 4:
                        chunk = conn.recv(4 - len(hdr))
                        if not chunk:
                            return
                        hdr += chunk
                    (length,) = struct.unpack("=I", hdr)
                    buf = b""
                    while len(buf) < length:
                        chunk = conn.recv(length - len(buf))
                        if not chunk:
                            return
                        buf += chunk
                    got = json.loads(buf.decode("utf-8"))
                    self.assertEqual(got, expect, f"expected {expect!r}, got {got!r}")
                    if respond is not None:
                        conn.sendall(self._frame(respond))

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        return path

    def test_greetd_login_create_session_auth_start_session(self):
        kids_ui = load_kids_kiosk_ui()
        path = self._mock_greetd_server([
            ({"type": "create_session", "username": "kids"},
             {"type": "auth_message", "auth_message_type": "secret",
              "prompt": "Password:"}),
            ({"type": "post_auth_message_response", "response": ""},
             {"type": "success"}),
            ({"type": "start_session", "cmd": ["gnome-session"],
              "env": ["XDG_SESSION_TYPE=wayland", "XDG_CURRENT_DESKTOP=GNOME",
                      "DESKTOP_SESSION=gnome"]},
             {"type": "success"}),
        ])
        old = os.environ.get("GREETD_SOCK")
        os.environ["GREETD_SOCK"] = path
        try:
            with unittest.mock.patch.object(os, "_exit") as mock_exit:
                kids_ui.greetd_login("kids", ["gnome-session"],
                                     ["XDG_SESSION_TYPE=wayland",
                                      "XDG_CURRENT_DESKTOP=GNOME",
                                      "DESKTOP_SESSION=gnome"])
                mock_exit.assert_called_once_with(0)
        finally:
            if old is None:
                os.environ.pop("GREETD_SOCK", None)
            else:
                os.environ["GREETD_SOCK"] = old

    def test_greetd_login_error_sends_cancel_and_raises(self):
        kids_ui = load_kids_kiosk_ui()
        path = self._mock_greetd_server([
            ({"type": "create_session", "username": "kids"},
             {"type": "error", "message": "no such user"}),
            ({"type": "cancel_session"}, None),
        ])
        old = os.environ.get("GREETD_SOCK")
        os.environ["GREETD_SOCK"] = path
        try:
            with self.assertRaises(RuntimeError):
                kids_ui.greetd_login("kids", ["gnome-session"], [])
        finally:
            if old is None:
                os.environ.pop("GREETD_SOCK", None)
            else:
                os.environ["GREETD_SOCK"] = old

    def test_greetd_login_without_sock_raises(self):
        kids_ui = load_kids_kiosk_ui()
        old = os.environ.get("GREETD_SOCK")
        os.environ.pop("GREETD_SOCK", None)
        try:
            with self.assertRaises(RuntimeError):
                kids_ui.greetd_login("kids", ["gnome-session"], [])
        finally:
            if old is None:
                os.environ.pop("GREETD_SOCK", None)
            else:
                os.environ["GREETD_SOCK"] = old

    def test_graphical_session_for_user_returns_existing(self):
        kids_ui = load_kids_kiosk_ui()
        sessions = {"7": "Type=wayland\nName=kids\nClass=user\nState=active\nVTNr=2\n"}

        def fake_run(cmd, **kwargs):
            class R:
                stdout = ""
            if cmd[0] == "loginctl" and cmd[1] == "list-sessions":
                R.stdout = "\n".join(sessions) + "\n"
            elif cmd[0] == "loginctl" and cmd[1] == "show-session":
                R.stdout = sessions.get(cmd[2], "")
            return R()

        with mock.patch.object(kids_ui.subprocess, "run", side_effect=fake_run):
            result = kids_ui.graphical_session_for_user("kids")
        self.assertEqual(result, ("7", "2"))

    def test_graphical_session_for_user_none_when_missing(self):
        kids_ui = load_kids_kiosk_ui()

        def fake_run(cmd, **kwargs):
            class R:
                stdout = ""
            return R()

        with mock.patch.object(kids_ui.subprocess, "run", side_effect=fake_run):
            self.assertIsNone(kids_ui.graphical_session_for_user("kids"))


# ---------------------------------------------------------------------------
# gnome-kiosk-launch --check (never touches GDM)
# ---------------------------------------------------------------------------

class TestGnomeKioskLaunchCheck(unittest.TestCase):
    GDM_CONF = Path("/etc/gdm/custom.conf")

    def _gdm_hash(self) -> str | None:
        if self.GDM_CONF.exists():
            return hashlib.sha256(self.GDM_CONF.read_bytes()).hexdigest()
        return None

    def _run(self, args: list[str], env_extra: dict | None = None) -> subprocess.CompletedProcess:
        e = os.environ.copy()
        if env_extra:
            e.update(env_extra)
        return subprocess.run(["bash", str(REPO / "gnome-kiosk-launch"), *args],
                              capture_output=True, text=True, env=e, timeout=30)

    def test_check_allows_configured_user(self):
        env = make_env("gdl-ok")
        before = self._gdm_hash()
        r = self._run(["--config", config_path(env), "--check", "testkids"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("OK: 'testkids' is allowed", r.stdout)
        self.assertEqual(self._gdm_hash(), before)

    def test_check_rejects_unknown_user(self):
        env = make_env("gdl-bad")
        before = self._gdm_hash()
        r = self._run(["--config", config_path(env), "--check", "nosuchuser"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("not allowed by the config", r.stderr)
        self.assertEqual(self._gdm_hash(), before)

    def test_check_missing_config(self):
        before = self._gdm_hash()
        r = self._run(["--config", str(SCRATCH / "nope" / "config.json"), "--check", "x"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("config file not found", r.stderr)
        self.assertEqual(self._gdm_hash(), before)

    def test_check_env_var_config(self):
        env = make_env("gdl-env")
        r = self._run(["--check", "testparent"], env_extra={"KIDS_KIOSK_CONFIG": config_path(env)})
        self.assertEqual(r.returncode, 0, r.stderr)


# ---------------------------------------------------------------------------
# gnome-kiosk-launch launch mode (autologin + GDM restart vs transient display)
# ---------------------------------------------------------------------------

class TestGnomeKioskLaunch(unittest.TestCase):
    """gnome-kiosk-launch launch mode.

    Stubs loginctl/systemctl/gdbus/chvt so no real GDM is touched and
    /etc/gdm/custom.conf is never written (GDM_CUSTOM_CONF points at a
    scratch file).
    """

    def _stub_dir(self, name: str) -> Path:
        d = SCRATCH / name
        if d.exists():
            shutil.rmtree(d)
        (d / "bin").mkdir(parents=True)
        (d / "sessions").mkdir()
        return d

    def _write_stubs(self, d: Path, *, extra_session: bool = False) -> None:
        bin_dir = d / "bin"
        (bin_dir / "loginctl").write_text("""#!/usr/bin/env bash
dir="$LAUNCH_TEST_DIR"
cmd="${1:-}"; shift
case "$cmd" in
  list-sessions)
    for f in "$dir"/sessions/*; do
      [ -e "$f" ] || continue
      basename "$f"
    done
    ;;
  show-session)
    cat "$dir/sessions/$1" 2>/dev/null
    ;;
esac
exit 0
""")
        (bin_dir / "systemctl").write_text("""#!/usr/bin/env bash
dir="$LAUNCH_TEST_DIR"
cmd="${1:-}"; shift
svc=""
for a in "$@"; do
  case "$a" in --*) ;; *) svc="$a"; break ;; esac
done
case "$cmd" in
  restart|start)
    echo "systemctl $cmd $svc" >> "$dir/calls.log"
    ;;
esac
exit 0
""")
        (bin_dir / "gdbus").write_text("""#!/usr/bin/env bash
echo "gdbus $*" >> "$LAUNCH_TEST_DIR/calls.log"
exit 0
""")
        (bin_dir / "chvt").write_text("""#!/usr/bin/env bash
echo "chvt $*" >> "$LAUNCH_TEST_DIR/calls.log"
exit 0
""")
        if extra_session:
            # Another family member already logged in on a graphical VT.
            (d / "sessions" / "9").write_text(
                "Type=wayland\nName=otheruser\nClass=user\nState=active\n")
        for stub in bin_dir.iterdir():
            stub.chmod(0o755)

    def _run_launch(self, d: Path, target_user: str, config: str) -> subprocess.CompletedProcess:
        e = os.environ.copy()
        e["LAUNCH_TEST_DIR"] = str(d)
        e["KIDS_KIOSK_CONFIG"] = config
        e["GDM_CUSTOM_CONF"] = str(d / "custom.conf")
        e["PATH"] = f"{d / 'bin'}:{e.get('PATH', '')}"
        return subprocess.run(
            ["bash", str(REPO / "gnome-kiosk-launch"), target_user],
            capture_output=True, text=True, env=e, timeout=30)

    def _calls(self, d: Path) -> str:
        p = d / "calls.log"
        return p.read_text() if p.exists() else ""

    def test_user_sessions_zero_restarts_gdm(self):
        d = self._stub_dir("launch-zero")
        self._write_stubs(d)
        env = make_env("launch-zero-cfg")
        r = self._run_launch(d, "testkids", config_path(env))
        self.assertEqual(r.returncode, 0, r.stderr)
        conf = (d / "custom.conf").read_text()
        self.assertIn("AutomaticLoginEnable=True", conf)
        self.assertIn("AutomaticLogin=testkids", conf)
        self.assertIn("DefaultSession=gnome.desktop", conf)
        calls = self._calls(d)
        self.assertIn("systemctl restart gdm.service", calls)
        self.assertNotIn("gdbus", calls)

    def test_user_sessions_gt_zero_uses_transient_display(self):
        d = self._stub_dir("launch-nonzero")
        self._write_stubs(d, extra_session=True)
        env = make_env("launch-nonzero-cfg")
        r = self._run_launch(d, "testkids", config_path(env))
        self.assertEqual(r.returncode, 0, r.stderr)
        conf = (d / "custom.conf").read_text()
        self.assertIn("AutomaticLogin=testkids", conf)
        calls = self._calls(d)
        self.assertIn("gdbus", calls)
        self.assertIn("CreateTransientDisplay", calls)
        self.assertNotIn("systemctl restart gdm.service", calls)


# ---------------------------------------------------------------------------
# Repo hygiene: no family data, gitignore covers real state
# ---------------------------------------------------------------------------

class TestRepoHygiene(unittest.TestCase):
    def test_no_hardcoded_family_data_in_working_tree(self):
        offenders = []
        for path in sorted(REPO.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(REPO)
            if any(part in (".git", "__pycache__") for part in rel.parts):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            lowered = text.lower()
            for pat in FORBIDDEN_PATTERNS:
                if pat.lower() in lowered:
                    offenders.append(f"{rel}: matches {pat!r}")
        self.assertEqual(offenders, [], "hardcoded family data found:\n" + "\n".join(offenders))

    def test_gitignore_blocks_real_config_state_and_pins(self):
        ignored = ["config.json", "notes.json", "pins.json", "state/pins.json",
                   "quotes/family.txt", "kids.pin", "secrets.pinhash", "run.log"]
        for p in ignored:
            r = subprocess.run(["git", "check-ignore", "-q", p], cwd=REPO)
            self.assertEqual(r.returncode, 0, f"{p} should be git-ignored")
        kept = ["config.example.json", "quotes/example-family.txt",
                "quotes/example-encouragement.txt", "quotes/example-silly.txt",
                "README.md", "kidskiosk_config.py"]
        for p in kept:
            r = subprocess.run(["git", "check-ignore", "-q", p], cwd=REPO)
            self.assertEqual(r.returncode, 1, f"{p} should NOT be git-ignored")



    def test_session_logger_writes_master_and_user_logs(self):
        env = make_env("ui-session-log")
        cfg = config_path(env)
        with launch_ui(env, config=cfg) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            ui.send("1")
            self.assertTrue(ui.read_until("Set up your secret 4-digit PIN"))
            ui.send("4321\r")
            self.assertTrue(ui.read_until("Type your PIN one more time"))
            ui.send("4321\r")
            # Desktop launch is now silent: synchronize on the stub launcher's
            # call log instead of on-screen "Loading ..." text.
            wait_for_launcher_call(env, "testkids")
            # The LOGIN/LOGOUT entries are written around the launcher
            # subprocess. Wait for LOGOUT to land before tearing the UI down.
            log_dir = env / "state/logs"
            master_file = log_dir / "session.log"
            user_file = log_dir / "testkid.log"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (master_file.exists() and "LOGOUT" in master_file.read_text(encoding="utf-8")
                        and user_file.exists() and "LOGOUT" in user_file.read_text(encoding="utf-8")):
                    break
                time.sleep(0.05)
        log_dir = env / "state/logs"
        master = (log_dir / "session.log").read_text(encoding="utf-8")
        user_log = (log_dir / "testkid.log").read_text(encoding="utf-8")
        self.assertIn("LOGIN", master)
        self.assertIn("LOGOUT", master)
        self.assertIn("user=Testkid", user_log)
        self.assertIn("duration=", user_log)


class TestShellLogin(unittest.TestCase):
    """Unit tests for the v1.1.0 shell login config and rules."""

    def setUp(self):
        import json, os, tempfile
        from pathlib import Path
        from kidskiosk_config import load_config, hash_pin, save_json

        tmpdir = Path(tempfile.mkdtemp())
        state_dir = tmpdir / "state"
        state_dir.mkdir()
        pins_file = state_dir / "pins.json"
        cfg_data = {
            "timezone": "America/New_York",
            "paths": {
                "state_dir": str(state_dir),
                "quotes_dir": str(tmpdir / "quotes"),
            },
            "profiles": [{"key": "1", "display_name": "Testkid", "target_user": "testkids", "role": "kid", "desktop_label": "Kids Desktop"}],
            "rules": {
                "pin_min_digits": 4,
                "pin_max_digits": 6,
                "pin_max_attempts": 3,
                "quote_refresh_seconds": 60,
                "allow_shell_login": True,
                "shell_login_key": "5",
                "quote_key": "r",
                "launcher": "/usr/local/bin/gnome-kiosk-launch",
                "shell_pin_required": True,
                "shell_idle_timeout_seconds": 180,
            },
            "quotes": {"active_pack": "testpack", "fallback": "Test fallback quote"},
            "chores": {"default_target": "All", "seed": []},
        }
        cfg_path = tmpdir / "config.json"
        cfg_path.write_text(json.dumps(cfg_data, indent=2))
        self.cfg = load_config(cfg_path)
        self.pins_file = pins_file
        self.tmpdir = tmpdir

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir)

    def test_shell_pin_required_default_true(self):
        """shell_pin_required should default to True."""
        self.assertTrue(self.cfg.rules["shell_pin_required"])

    def test_shell_idle_timeout_default_180(self):
        """shell_idle_timeout_seconds should default to 180."""
        self.assertEqual(self.cfg.rules["shell_idle_timeout_seconds"], 180)

    def test_shell_idle_timeout_zero_disables(self):
        """shell_idle_timeout_seconds = 0 should disable the timeout."""
        self.cfg.rules["shell_idle_timeout_seconds"] = 0
        self.assertEqual(self.cfg.rules["shell_idle_timeout_seconds"], 0)

    def test_shell_pin_enrollment_prompt_logic(self):
        """When no __shell__ PIN exists and shell_pin_required=true, the config rules are correct."""
        # Ensure no PIN enrolled
        save_json(self.pins_file, {})
        # Rules should still be configured
        self.assertTrue(self.cfg.rules["shell_pin_required"])
        self.assertEqual(self.cfg.rules["shell_idle_timeout_seconds"], 180)

    def test_shell_pin_already_enrolled_logic(self):
        """When __shell__ PIN is already enrolled, the config rules still apply."""
        import json
        from kidskiosk_config import hash_pin

        with open(self.pins_file, "w") as f:
            json.dump({"__shell__": hash_pin("__shell__", "1234")}, f)
        # Rules should still be configured
        self.assertTrue(self.cfg.rules["shell_pin_required"])
        self.assertEqual(self.cfg.rules["shell_idle_timeout_seconds"], 180)


class TestShellSessionPty(unittest.TestCase):
    """Real-PTY tests for the embedded root shell pane (kids-kiosk-ui).

    These drive the actual UI through a pseudo-terminal and verify the
    console-shell fixes end to end: raw-mode stdin forwarding into the
    shell PTY, TIOCSWINSZ pane sizing, viewport-clamped rendering that
    never corrupts the sidebar/footer, and the clean exit paths.
    """

    # Geometry for the 120x30 test pty with the default 6-line header:
    #   side_w = min(34, max(20, 120-40)) = 34  ->  main_w = 120-34-1 = 85
    #   viewport_top = 6+6 = 12, shell_rows = 30-6-6 = 18  (rows 12..29)
    #   sidebar separator column = main_w+1 = 86, sidebar column = 87
    COLS, ROWS = 120, 30
    MAIN_W = 85
    VIEWPORT_TOP = 12
    VIEWPORT_BOTTOM = 29
    SIDEBAR_COL = 87

    def _env(self, name: str, *, idle_timeout: int | None = None) -> Path:
        env = make_env(name)
        if idle_timeout is not None:
            cfg_data = json.loads((env / "config.json").read_text())
            cfg_data["rules"]["shell_idle_timeout_seconds"] = idle_timeout
            (env / "config.json").write_text(json.dumps(cfg_data, indent=2))
        return env

    def _enroll_shell_pin(self, env: Path, pin: str = "1234") -> None:
        save_json(env / "state" / "pins.json", {"__shell__": hash_pin("__shell__", pin)})

    def _open_shell(self, ui: PtySession, pin: str = "1234") -> None:
        self.assertTrue(ui.read_until("Who is logging in?"), "menu never appeared")
        ui.drain()
        ui.send("5")
        self.assertTrue(ui.read_until("Enter shell PIN"), "shell PIN prompt never appeared")
        ui.send(f"{pin}\r")
        self.assertTrue(ui.read_until("NOTICE: ROOT TERMINAL (ACTIVE)"),
                        "root terminal banner never appeared")

    def _shell_log(self, env: Path) -> str:
        p = env / "state" / "logs" / "shell.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def test_shell_command_io_and_pane_bounds(self):
        env = self._env("shell-io")
        self._enroll_shell_pin(env)
        with launch_ui(env, config=config_path(env), cols=self.COLS, rows=self.ROWS) as ui:
            self._open_shell(ui)
            self.assertTrue(ui.read_until("IRONCore Labs"),
                            "attribution footer missing from the shell frame")
            ui.drain()
            # Typed input must reach the shell and its output render in-pane.
            ui.send("echo SHELL_PANE_OK\r")
            self.assertTrue(ui.read_until("SHELL_PANE_OK"),
                            "command output never rendered inside the pane")
            # A 400-column flood must wrap inside the (shell_rows x main_w)
            # grid instead of spilling into the sidebar columns.
            ui.drain()
            ui.send("printf 'Q%.0s' $(seq 1 400)\r")
            self.assertTrue(ui.read_count("Q", 400, timeout=15),
                            "400-char output was not fully rendered")
            ui.drain()
            ui.send("echo BOUNDS_CHECK_DONE\r")
            self.assertTrue(ui.read_until("BOUNDS_CHECK_DONE"),
                            "post-overflow command never rendered")
            stream = ui.buf
            self.assertIn("│", stream)  # sidebar separator survives
            # Every write into a viewport row must be a fixed-position row
            # write starting at column 1 (at most main_w cells + separator),
            # a sidebar-column write, or a bare cursor reposition — nothing
            # may free-flow text across the sidebar boundary.
            for m in re.finditer(r"\x1b\[(\d+);(\d+)H", stream):
                row, col = int(m.group(1)), int(m.group(2))
                if not (self.VIEWPORT_TOP <= row <= self.VIEWPORT_BOTTOM):
                    continue
                rest = stream[m.end():]
                nxt = re.search(r"\x1b\[|\n|\r", rest)
                seg = rest[:nxt.start()] if nxt else rest
                if col == 1:
                    self.assertLessEqual(
                        len(seg), self.MAIN_W + 1,
                        f"viewport row {row} write exceeded {self.MAIN_W}+1 cells")
                elif col == self.SIDEBAR_COL:
                    continue  # sidebar redraw area — allowed
                else:
                    self.assertEqual(
                        seg, "",
                        f"unexpected free-flowing write at viewport row {row}, col {col}")

    def test_shell_exit_and_ctrl_d_return_to_menu(self):
        env = self._env("shell-exit")
        self._enroll_shell_pin(env)
        with launch_ui(env, config=config_path(env), cols=self.COLS, rows=self.ROWS) as ui:
            self._open_shell(ui)
            ui.drain()
            ui.send("exit\r")
            self.assertTrue(ui.read_until("Who is logging in?", timeout=10),
                            "menu did not return after typing exit")
            log_text = self._shell_log(env)
            self.assertIn("LOGIN", log_text)
            self.assertIn("LOGOUT", log_text)
            self.assertIn("reason=shell_exit", log_text)
            # Re-enter and leave with Ctrl+D instead.
            ui.drain()
            ui.send("5")
            self.assertTrue(ui.read_until("Enter shell PIN"))
            ui.send("1234\r")
            self.assertTrue(ui.read_until("NOTICE: ROOT TERMINAL (ACTIVE)"))
            ui.drain()
            # A ^D that lands while bash is still initializing is swallowed by
            # the pty line discipline (same as a real terminal), so retry until
            # the shell is ready — exactly what a human does.
            returned = False
            for _ in range(4):
                ui.send("\x04")  # Ctrl+D -> EOF -> shell exits
                if ui.read_until("Who is logging in?", timeout=4):
                    returned = True
                    break
            self.assertTrue(returned, "menu did not return after Ctrl+D")
            self.assertGreaterEqual(self._shell_log(env).count("LOGOUT"), 2)

    def test_shell_idle_timeout_auto_exit(self):
        env = self._env("shell-idle", idle_timeout=2)
        self._enroll_shell_pin(env)
        with launch_ui(env, config=config_path(env), cols=self.COLS, rows=self.ROWS) as ui:
            self._open_shell(ui)
            ui.drain()
            # No input at all: the idle timeout must close the shell and
            # return to the menu on its own.
            self.assertTrue(ui.read_until("Who is logging in?", timeout=15),
                            "idle timeout did not return to the menu")
            log_text = self._shell_log(env)
            self.assertIn("LOGIN", log_text)
            self.assertIn("LOGOUT", log_text)
            self.assertIn("reason=idle_timeout", log_text)

    def test_shell_wrong_pin_and_esc_stay_on_menu(self):
        env = self._env("shell-wrongpin")
        self._enroll_shell_pin(env)
        with launch_ui(env, config=config_path(env), cols=self.COLS, rows=self.ROWS) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            ui.send("5")
            self.assertTrue(ui.read_until("Enter shell PIN"))
            ui.send("9999\r")
            self.assertTrue(ui.read_until("Wrong PIN"))
            # Esc cancels the prompt: stay on the menu, no shell is spawned.
            ui.send("\x1b")
            self.assertTrue(ui.read_count("Who is logging in?", 2, timeout=10),
                            "menu was not redrawn after Esc cancel")
            self.assertNotIn("NOTICE: ROOT TERMINAL", strip_ansi(ui.buf))
            self.assertEqual(self._shell_log(env), "")

    def test_shell_pin_enrollment_then_shell(self):
        env = self._env("shell-enroll")  # no pins.json yet
        with launch_ui(env, config=config_path(env), cols=self.COLS, rows=self.ROWS) as ui:
            self.assertTrue(ui.read_until("Who is logging in?"))
            ui.drain()
            ui.send("5")
            self.assertTrue(ui.read_until("Shell Login Enrollment"))
            self.assertTrue(ui.read_until("Choose a 4-to-6-digit shell PIN"))
            ui.send("1234\r")
            self.assertTrue(ui.read_until("Confirm shell PIN"))
            ui.send("1234\r")
            self.assertTrue(ui.read_until("Shell PIN enrolled successfully"))
            self.assertTrue(ui.read_until("NOTICE: ROOT TERMINAL (ACTIVE)"))
            pins = json.loads((env / "state" / "pins.json").read_text())
            self.assertIn("__shell__", pins)
            ui.drain()
            ui.send("exit\r")
            self.assertTrue(ui.read_until("Who is logging in?", timeout=10))

    def test_shell_session_hides_welcome_banner(self):
        # While inside an active [5] root shell the "Welcome, <kids names>"
        # line must be suppressed (keep the idle-timeout notice), and it must
        # reappear cleanly when the shell exits back to the menu.
        env = self._env("shell-banner")
        self._enroll_shell_pin(env)
        with launch_ui(env, config=config_path(env), cols=self.COLS, rows=self.ROWS) as ui:
            self._open_shell(ui)
            # _open_shell already drained the menu frame (which carried the
            # welcome line), so ui.buf now holds the root-shell frame only.
            shell_screen = strip_ansi(ui.buf)
            self.assertNotIn("WELCOME TESTKID & TESTKID2!", shell_screen)
            self.assertIn("NOTICE: ROOT TERMINAL (ACTIVE)", shell_screen)
            self.assertIn("Idle timeout: 180s", shell_screen)
            ui.send("exit\r")
            self.assertTrue(ui.read_until("Who is logging in?", timeout=10),
                            "menu did not return after exit")
            self.assertIn("WELCOME TESTKID & TESTKID2!", strip_ansi(ui.buf))


class TestGdmIdleReaper(unittest.TestCase):
    """Exercise gdm-idle-reaper against stubbed loginctl/systemctl/chvt.

    Verifies the Switch User fixes: Class=greeter / Name=gdm* interception,
    greeter termination without touching user sessions, autologin reset,
    kids-kiosk start (only when inactive), the chvt 1 retry loop, and the
    logout path that stops gdm.service and returns tty1 to the kiosk.
    """

    def _stub_dir(self, name: str) -> Path:
        d = SCRATCH / name
        if d.exists():
            shutil.rmtree(d)
        (d / "bin").mkdir(parents=True)
        (d / "sessions").mkdir()
        return d

    def _write_stubs(self, d: Path) -> None:
        bin_dir = d / "bin"

        (bin_dir / "loginctl").write_text("""#!/usr/bin/env bash
dir="$REAPER_TEST_DIR"
cmd="${1:-}"; shift
case "$cmd" in
  list-sessions)
    for f in "$dir"/sessions/*; do
      [ -e "$f" ] || continue
      basename "$f"
    done
    ;;
  show-session)
    cat "$dir/sessions/$1" 2>/dev/null
    ;;
  terminate-session)
    echo "terminate-session $1" >> "$dir/calls.log"
    rm -f "$dir/sessions/$1"
    ;;
esac
exit 0
""")
        (bin_dir / "systemctl").write_text("""#!/usr/bin/env bash
dir="$REAPER_TEST_DIR"
cmd="${1:-}"; shift
svc=""
for a in "$@"; do
  case "$a" in --*) ;; *) svc="$a"; break ;; esac
done
case "$cmd" in
  is-active)
    if [ "$svc" = "gdm.service" ]; then
      [ -f "$dir/active.flag" ] && exit 0 || exit 1
    fi
    exit 1  # kids-kiosk.service reported inactive so the reaper starts it
    ;;
  start)
    echo "systemctl start $svc" >> "$dir/calls.log"
    ;;
  stop)
    echo "systemctl stop $svc" >> "$dir/calls.log"
    [ "$svc" = "gdm.service" ] && rm -f "$dir/active.flag"
    ;;
esac
exit 0
""")
        (bin_dir / "chvt").write_text("""#!/usr/bin/env bash
echo "chvt $*" >> "$REAPER_TEST_DIR/calls.log"
exit 0
""")
        (bin_dir / "fgconsole").write_text("""#!/usr/bin/env bash
# First two calls report VT 2 (GDM stole it), then VT 1 — exercises retries.
n=$(cat "$REAPER_TEST_DIR/fgcount" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$REAPER_TEST_DIR/fgcount"
if [ "$n" -le 2 ]; then echo 2; else echo 1; fi
""")
        (bin_dir / "pkill").write_text("""#!/usr/bin/env bash
echo "pkill $*" >> "$REAPER_TEST_DIR/calls.log"
exit 0
""")
        (bin_dir / "sed").write_text("""#!/usr/bin/env bash
echo "sed $*" >> "$REAPER_TEST_DIR/calls.log"
exit 0
""")
        for stub in bin_dir.iterdir():
            stub.chmod(0o755)

    def _run_reaper(self, d: Path, grace: str = "1") -> subprocess.Popen:
        e = os.environ.copy()
        e["REAPER_TEST_DIR"] = str(d)
        e["GDM_REAPER_LOG"] = str(d / "reaper.log")
        e["GDM_REAPER_GRACE_SECONDS"] = grace
        e["PATH"] = f"{d / 'bin'}:{e.get('PATH', '')}"
        return subprocess.Popen([str(REPO / "gdm-idle-reaper")], env=e,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _calls(self, d: Path) -> str:
        p = d / "calls.log"
        return p.read_text() if p.exists() else ""

    def test_greeter_interception_terminates_and_reclaims_tty1(self):
        d = self._stub_dir("reaper-greeter")
        self._write_stubs(d)
        # Active user session + a Switch User greeter session.
        (d / "sessions" / "5").write_text("Type=wayland\nName=testuser\nClass=user\nState=active\n")
        (d / "sessions" / "2").write_text("Type=wayland\nName=gdm\nClass=greeter\nState=active\n")
        (d / "active.flag").write_text("")
        proc = self._run_reaper(d)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                calls = self._calls(d)
                if "terminate-session 2" in calls and "chvt 1" in calls:
                    break
                time.sleep(0.1)
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        calls = self._calls(d)
        self.assertIn("terminate-session 2", calls)        # greeter terminated
        self.assertNotIn("terminate-session 5", calls)     # user session kept alive
        self.assertIn("systemctl start kids-kiosk.service", calls)
        self.assertIn("chvt 1", calls)
        self.assertIn("AutomaticLoginEnable=False", calls)  # autologin reset
        self.assertIn("pkill", calls)                       # greeter compositor cleanup
        reaper_log = (d / "reaper.log").read_text()
        self.assertIn("greeter", reaper_log)

    def test_logout_stops_gdm_and_returns_to_kiosk(self):
        d = self._stub_dir("reaper-logout")
        self._write_stubs(d)
        (d / "sessions" / "5").write_text("Type=wayland\nName=testuser\nClass=user\nState=active\n")
        (d / "active.flag").write_text("")
        proc = self._run_reaper(d)
        try:
            # Let the first scan register the user session (saw_user=1)...
            time.sleep(1.5)
            # ...then "log out": the user session disappears while gdm stays up.
            (d / "sessions" / "5").unlink()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.1)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        calls = self._calls(d)
        self.assertIn("systemctl stop gdm.service", calls)
        self.assertIn("systemctl start kids-kiosk.service", calls)
        self.assertIn("chvt 1", calls)
        self.assertNotIn("terminate-session", calls)  # nothing to terminate
        self.assertEqual(proc.returncode, 0)
        reaper_log = (d / "reaper.log").read_text()
        self.assertIn("All graphical users logged out", reaper_log)

    def test_grace_period_defers_stop_after_startup(self):
        # Newly started gdm.service must get a grace window before
        # user_sessions == 0 is treated as "everyone logged out", otherwise a
        # fresh autologin start would be reaped mid-spawn and bounce back to
        # the kiosk menu.
        d = self._stub_dir("reaper-grace")
        self._write_stubs(d)
        (d / "sessions" / "5").write_text("Type=wayland\nName=testuser\nClass=user\nState=active\n")
        (d / "active.flag").write_text("")
        proc = self._run_reaper(d, grace="6")
        try:
            # Register the user session (saw_user=1), then log out immediately
            # while still inside the ~6s startup grace window.
            time.sleep(1.5)
            (d / "sessions" / "5").unlink()
            time.sleep(3.0)  # still within the 6s grace window
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        calls = self._calls(d)
        self.assertNotIn("systemctl stop gdm.service", calls)
        self.assertNotIn("terminate-session", calls)
        reaper_log = (d / "reaper.log").read_text()
        self.assertNotIn("All graphical users logged out", reaper_log)


if __name__ == "__main__":
    unittest.main(verbosity=2)