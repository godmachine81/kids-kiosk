#!/usr/bin/env python3
"""Shared configuration loader for the kids-kiosk scripts.

Every script in this project reads user-specific settings (profile names,
Linux usernames, PIN rules, file locations, quote packs, chores) from a
single JSON config file, so no family data is ever hardcoded.

Config file resolution order (first match wins):

  1. ``--config PATH``          (command-line flag)
  2. ``$KIDS_KIOSK_CONFIG``     (environment variable)
  3. ``~/.config/kids-kiosk/config.json``   (default)

Install note: this module must sit next to the other scripts
(e.g. all of them in ``/usr/local/bin``) so the ``import`` works.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "CONFIG_ENV_VAR",
    "Config",
    "ConfigError",
    "DEFAULT_AIBRIDGE_MONITOR",
    "DEFAULT_ASCII_HEADER",
    "DEFAULT_FOOTER_TEXT",
    "DEFAULT_SIDEBAR",
    "Profile",
    "Paths",
    "VERSION",
    "default_config_path",
    "ensure_parent_dir",
    "hash_pin",
    "load_config",
    "load_json",
    "pick_quote",
    "pop_config_option",
    "read_quote_lines",
    "resolve_config_path",
    "save_json",
]

DEFAULT_CONFIG_PATH = "~/.config/kids-kiosk/config.json"
CONFIG_ENV_VAR = "KIDS_KIOSK_CONFIG"

VALID_ROLES = ("kid", "admin")
_PACK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

DEFAULT_RULES: dict = {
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
}

# IRONCORE LABS branding header (figlet "standard" font, ~67 columns wide).
# Override with banner.ascii_header in the config file (e.g. a generic
# FAMILY KIOSK banner for public example configs).
DEFAULT_ASCII_HEADER: tuple[str, ...] = (
    r"  ___                 ____                  _          _         ",
    r" |_ _|_ __ ___  _ __ / ___|___  _ __ ___   | |    __ _| |__  ___ ",
    r"  | || '__/ _ \| '_ \ |   / _ \| '__/ _ \  | |   / _` | '_ \/ __|",
    "  | || | | (_) | | | | |__| (_) | | |  __/  | |__| (_| | |_) \\__ \\",
    r" |___|_|  \___/|_| |_|\____\___/|_|  \___|  |_____\__,_|_.__/|___/",
    r"              [ I R O N C O R E   L A B S ]",
)

DEFAULT_FOOTER_TEXT = (
    "IRONCore Labs  •  Ricky Lance Poore  •  tekpros@proton.me  •  "
    "https://github.com  •  https://github.io"
)

DEFAULT_SIDEBAR: dict = {
    "enabled": True,
    "width": 34,          # columns reserved for the sidebar pane
    "min_width": 100,     # stack the sidebar underneath below this terminal width
    "refresh_seconds": 5,
    "hosts": [],          # extra machines: [{"name": "...", "ssh_target": "..."}]
}

# Optional ai-bridge health + quota gauge rendered in the sidebar (kid-sysmon).
# Disabled by default; when enabled the kiosk polls <url>/admin/quotas
# (Bearer api_key) on the existing sidebar refresh cycle and renders one
# compact pool status line.
DEFAULT_AIBRIDGE_MONITOR: dict = {
    "enabled": False,
    "url": "http://localhost:9000",   # base URL of the ai-bridge gateway
    "api_key": "",             # optional; sent as 'Authorization: Bearer <key>'
}

# Running kiosk build tag. Appended to the green attribution footer in
# kids-kiosk-ui so the active deployed build is always visible on tty1.
VERSION = "v1.2.4"


class ConfigError(Exception):
    """Raised when the config file is missing, unreadable, or invalid."""


# ---------------------------------------------------------------------------
# Config file location
# ---------------------------------------------------------------------------

def default_config_path() -> Path:
    """The default config location: ~/.config/kids-kiosk/config.json"""
    return Path(DEFAULT_CONFIG_PATH).expanduser()


def resolve_config_path(cli_path: str | None = None) -> Path:
    """Apply the resolution order: --config flag > env var > default path."""
    if cli_path:
        return Path(cli_path).expanduser()
    env_val = os.environ.get(CONFIG_ENV_VAR, "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return default_config_path()


def pop_config_option(argv: list[str]) -> tuple[list[str], str | None]:
    """Strip a ``--config PATH`` / ``--config=PATH`` option out of argv.

    Returns ``(remaining_argv, config_path_or_None)``. The option may appear
    anywhere in argv (for example after the subcommand name).
    """
    argv = list(argv)
    for i, arg in enumerate(argv):
        if arg == "--config":
            if i + 1 >= len(argv):
                raise ConfigError("--config requires a path argument")
            return argv[:i] + argv[i + 2:], argv[i + 1]
        if arg.startswith("--config="):
            return argv[:i] + argv[i + 1:], arg[len("--config="):]
    return argv, None


def pop_shell_timeout(argv: list[str]) -> tuple[list[str], int | None]:
    """Strip a ``--shell-timeout SECONDS`` option out of argv.

    Returns ``(remaining_argv, seconds_or_None)``. The option may appear
    anywhere in argv.
    """
    argv = list(argv)
    for i, arg in enumerate(argv):
        if arg == "--shell-timeout":
            if i + 1 >= len(argv):
                raise ConfigError("--shell-timeout requires a seconds argument")
            try:
                val = int(argv[i + 1])
            except ValueError:
                raise ConfigError("--shell-timeout requires an integer seconds value")
            return argv[:i] + argv[i + 2:], val
        if arg.startswith("--shell-timeout="):
            try:
                val = int(arg[len("--shell-timeout="):])
            except ValueError:
                raise ConfigError("--shell-timeout= requires an integer seconds value")
            return argv[:i] + argv[i + 1:], val
    return argv, None


# ---------------------------------------------------------------------------
# Small helpers shared by the scripts
# ---------------------------------------------------------------------------

def ensure_parent_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _strip_doc_keys(value):
    """Drop ``_``-prefixed documentation keys from a nested config section.

    Top-level ``_`` keys are stripped in ``Config.from_dict``; this does the
    same for nested sections so example configs can carry ``_about`` notes.
    Non-dict values pass through untouched (callers validate the type).
    """
    if not isinstance(value, dict):
        return value
    return {k: v for k, v in value.items() if not str(k).startswith("_")}


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    ensure_parent_dir(path)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def hash_pin(who: str, pin: str) -> str:
    """SHA-256 of ``who:pin``.

    Keep this algorithm stable: existing pins.json files depend on it.
    """
    return hashlib.sha256(f"{who}:{pin}".encode("utf-8")).hexdigest()


def read_quote_lines(path: Path) -> list[str]:
    """Non-empty, stripped lines of a quote pack file ([] if missing)."""
    if path.is_file():
        return [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    return []


def pick_quote(cfg: "Config") -> str:
    """A random line from the active quote pack, or the configured fallback."""
    lines = read_quote_lines(cfg.quotes_file)
    if lines:
        return random.choice(lines)
    return cfg.quotes["fallback"]


# ---------------------------------------------------------------------------
# Config model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Paths:
    state_dir: Path
    notes_file: Path
    pins_file: Path
    log_file: Path
    quotes_dir: Path
    log_dir: Path | None = None

    @property
    def effective_log_dir(self) -> Path:
        """Directory for master ``session.log`` and per-user ``<slug>.log``.

        Defaults to ``<state_dir>/logs`` when ``paths.log_dir`` is unset;
        set ``paths.log_dir`` (e.g. ``/var/log/kids-kiosk``) to override.
        """
        return self.log_dir if self.log_dir is not None else self.state_dir / "logs"


@dataclass(frozen=True)
class Profile:
    key: str
    display_name: str
    target_user: str
    role: str = "kid"
    desktop_label: str = "Desktop"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class Config:
    """Validated, ready-to-use view of a kids-kiosk config file."""

    def __init__(
        self,
        *,
        timezone: str,
        paths: Paths,
        profiles: tuple[Profile, ...],
        rules: dict,
        quotes: dict,
        chores_seed: list,
        chores_default_target: str,
        welcome_line_override: str | None,
        ascii_header: tuple[str, ...] = (),
        sidebar: dict | None = None,
        aibridge_monitor: dict | None = None,
        footer: dict | None = None,
        source_path: Path,
    ) -> None:
        self.timezone = timezone
        self.paths = paths
        self.profiles = profiles
        self.rules = rules
        self.quotes = quotes
        self.chores_seed = chores_seed
        self.chores_default_target = chores_default_target
        self.welcome_line_override = welcome_line_override
        self.ascii_header = ascii_header
        self.sidebar = sidebar if sidebar is not None else dict(DEFAULT_SIDEBAR)
        self.aibridge_monitor = aibridge_monitor if aibridge_monitor is not None else dict(DEFAULT_AIBRIDGE_MONITOR)
        self.footer = footer if footer is not None else {"text": DEFAULT_FOOTER_TEXT, "clickable": False}
        self.source_path = source_path

    # -- convenience accessors ------------------------------------------------

    @property
    def profiles_by_key(self) -> dict[str, Profile]:
        return {p.key: p for p in self.profiles}

    @property
    def admin_profile(self) -> Profile | None:
        for p in self.profiles:
            if p.is_admin:
                return p
        return None

    @property
    def kid_profiles(self) -> tuple[Profile, ...]:
        return tuple(p for p in self.profiles if not p.is_admin)

    @property
    def note_sender(self) -> str:
        """Label used when telling kids who left a note (the admin's name)."""
        admin = self.admin_profile
        return admin.display_name if admin else "Admin"

    @property
    def quotes_file(self) -> Path:
        return self.paths.quotes_dir / f"{self.quotes['active_pack']}.txt"

    @property
    def welcome_line(self) -> str:
        """Banner title: config override, or auto-generated from kid names."""
        if self.welcome_line_override:
            return self.welcome_line_override
        names = [p.display_name.upper() for p in (self.kid_profiles or self.profiles)]
        if not names:
            return "WELCOME!"
        if len(names) == 1:
            return f"WELCOME {names[0]}!"
        return "WELCOME " + ", ".join(names[:-1]) + " & " + names[-1] + "!"

    # -- loading ---------------------------------------------------------------

    @classmethod
    def from_dict(cls, data, source_path: Path) -> "Config":
        if not isinstance(data, dict):
            raise ConfigError(f"{source_path}: top level of the config must be a JSON object")

        # Keys starting with "_" are documentation; ignore them.
        data = {k: v for k, v in data.items() if not k.startswith("_")}

        # -- timezone ----------------------------------------------------------
        timezone = str(data.get("timezone", "UTC"))
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ConfigError(f"{source_path}: invalid timezone {timezone!r} (use an IANA name like 'America/New_York')")

        # -- paths ---------------------------------------------------------------
        raw_paths = _strip_doc_keys(data.get("paths", {}))
        if not isinstance(raw_paths, dict):
            raise ConfigError(f"{source_path}: 'paths' must be an object")
        state_dir = Path(str(raw_paths.get("state_dir", "~/.local/share/kids-kiosk"))).expanduser()
        quotes_dir = Path(str(raw_paths.get("quotes_dir", "~/.config/kids-kiosk/quotes"))).expanduser()
        raw_log_dir = raw_paths.get("log_dir")
        if raw_log_dir is not None and not isinstance(raw_log_dir, str):
            raise ConfigError(f"{source_path}: paths.log_dir must be a string")
        log_dir = Path(raw_log_dir).expanduser() if raw_log_dir and raw_log_dir.strip() else None
        paths = Paths(
            state_dir=state_dir,
            notes_file=Path(str(raw_paths.get("notes_file", state_dir / "notes.json"))).expanduser(),
            pins_file=Path(str(raw_paths.get("pins_file", state_dir / "pins.json"))).expanduser(),
            log_file=Path(str(raw_paths.get("log_file", state_dir / "kids-kiosk.log"))).expanduser(),
            quotes_dir=quotes_dir,
            log_dir=log_dir,
        )

        # -- profiles --------------------------------------------------------------
        raw_profiles = data.get("profiles")
        if not isinstance(raw_profiles, list) or not raw_profiles:
            raise ConfigError(
                f"{source_path}: 'profiles' must be a non-empty list "
                "(see config.example.json for the format)"
            )
        profiles: list[Profile] = []
        seen_keys: set[str] = set()
        seen_names: set[str] = set()
        for i, raw in enumerate(raw_profiles):
            if not isinstance(raw, dict):
                raise ConfigError(f"{source_path}: profiles[{i}] must be an object")
            key = str(raw.get("key", "")).strip().lower()
            display_name = str(raw.get("display_name", "")).strip()
            target_user = str(raw.get("target_user", "")).strip()
            role = str(raw.get("role", "kid")).strip().lower()
            desktop_label = str(raw.get("desktop_label", "Desktop")).strip() or "Desktop"
            if not key:
                raise ConfigError(f"{source_path}: profiles[{i}] is missing 'key' (the menu number/letter)")
            if not display_name:
                raise ConfigError(f"{source_path}: profiles[{i}] ({key}) is missing 'display_name'")
            if not target_user:
                raise ConfigError(f"{source_path}: profiles[{i}] ({display_name}) is missing 'target_user' (the Linux account)")
            if role not in VALID_ROLES:
                raise ConfigError(f"{source_path}: profiles[{i}] ({display_name}) has role {role!r}; use 'kid' or 'admin'")
            if key in seen_keys:
                raise ConfigError(f"{source_path}: duplicate profile key {key!r}")
            if display_name.lower() in seen_names:
                raise ConfigError(f"{source_path}: duplicate display_name {display_name!r} (PINs are stored per display name)")
            seen_keys.add(key)
            seen_names.add(display_name.lower())
            profiles.append(Profile(key=key, display_name=display_name, target_user=target_user,
                                    role=role, desktop_label=desktop_label))

        # -- rules -------------------------------------------------------------------
        raw_rules = _strip_doc_keys(data.get("rules", {}))
        if not isinstance(raw_rules, dict):
            raise ConfigError(f"{source_path}: 'rules' must be an object")
        rules = dict(DEFAULT_RULES)
        for k, v in raw_rules.items():
            if k in rules:
                rules[k] = v
        unknown = set(raw_rules) - set(DEFAULT_RULES)
        if unknown:
            raise ConfigError(f"{source_path}: unknown rule(s): {', '.join(sorted(unknown))}")

        def _int(name: str, minimum: int, maximum: int) -> int:
            try:
                val = int(rules[name])
            except (TypeError, ValueError):
                raise ConfigError(f"{source_path}: rules.{name} must be an integer")
            if not (minimum <= val <= maximum):
                raise ConfigError(f"{source_path}: rules.{name} must be between {minimum} and {maximum}")
            return val

        rules["pin_min_digits"] = _int("pin_min_digits", 1, 12)
        rules["pin_max_digits"] = _int("pin_max_digits", 1, 12)
        if rules["pin_max_digits"] < rules["pin_min_digits"]:
            raise ConfigError(f"{source_path}: rules.pin_max_digits must be >= rules.pin_min_digits")
        rules["pin_max_attempts"] = _int("pin_max_attempts", 1, 10)
        try:
            rules["quote_refresh_seconds"] = float(rules["quote_refresh_seconds"])
        except (TypeError, ValueError):
            raise ConfigError(f"{source_path}: rules.quote_refresh_seconds must be a number")
        if rules["quote_refresh_seconds"] <= 0:
            raise ConfigError(f"{source_path}: rules.quote_refresh_seconds must be > 0")
        rules["allow_shell_login"] = bool(rules["allow_shell_login"])
        rules["quote_key"] = str(rules["quote_key"]).strip().lower() or "r"
        rules["shell_login_key"] = str(rules["shell_login_key"]).strip().lower()
        rules["launcher"] = str(rules["launcher"]).strip()
        if not rules["launcher"]:
            raise ConfigError(f"{source_path}: rules.launcher must not be empty")

        # -- new shell PIN rules -----------------------------------------------
        rules["shell_pin_required"] = bool(rules["shell_pin_required"])
        rules["shell_idle_timeout_seconds"] = _int("shell_idle_timeout_seconds", 0, 3600)
        # -----------------------------------------------------------------------

        profile_keys = {p.key for p in profiles}
        if rules["allow_shell_login"]:
            clash = profile_keys | {rules["quote_key"]}
            if rules["shell_login_key"] in clash:
                raise ConfigError(
                    f"{source_path}: rules.shell_login_key {rules['shell_login_key']!r} collides with a profile key or the quote key"
                )
        if rules["quote_key"] in profile_keys:
            raise ConfigError(f"{source_path}: rules.quote_key {rules['quote_key']!r} collides with a profile key")

        # -- quotes --------------------------------------------------------------------
        raw_quotes = _strip_doc_keys(data.get("quotes", {}))
        if not isinstance(raw_quotes, dict):
            raise ConfigError(f"{source_path}: 'quotes' must be an object")
        active_pack = str(raw_quotes.get("active_pack", "family")).strip()
        if not _PACK_NAME_RE.match(active_pack):
            raise ConfigError(
                f"{source_path}: quotes.active_pack {active_pack!r} may only contain letters, numbers, '-' and '_'"
            )
        fallback = str(raw_quotes.get("fallback", "Have an awesome day!"))
        quotes = {"active_pack": active_pack, "fallback": fallback}

        # -- chores ----------------------------------------------------------------------
        raw_chores = _strip_doc_keys(data.get("chores", {}))
        if not isinstance(raw_chores, dict):
            raise ConfigError(f"{source_path}: 'chores' must be an object")
        default_target = str(raw_chores.get("default_target", "All")).strip() or "All"
        raw_seed = raw_chores.get("seed", [])
        if not isinstance(raw_seed, list):
            raise ConfigError(f"{source_path}: chores.seed must be a list")
        chores_seed: list[dict] = []
        for i, entry in enumerate(raw_seed):
            if not isinstance(entry, dict) or not str(entry.get("text", "")).strip():
                raise ConfigError(f"{source_path}: chores.seed[{i}] must be an object with a non-empty 'text'")
            chores_seed.append({"target": str(entry.get("target", "")).strip() or default_target,
                                "text": str(entry["text"]).strip()})

        # -- banner ----------------------------------------------------------------------------
        raw_banner = _strip_doc_keys(data.get("banner", {}))
        if not isinstance(raw_banner, dict):
            raise ConfigError(f"{source_path}: 'banner' must be an object")
        welcome_line_override = raw_banner.get("welcome_line")
        if welcome_line_override is not None:
            welcome_line_override = str(welcome_line_override).strip() or None

        raw_header = raw_banner.get("ascii_header")
        if raw_header is None:
            ascii_header = DEFAULT_ASCII_HEADER
        elif isinstance(raw_header, str):
            ascii_header = tuple(l.rstrip() for l in raw_header.splitlines() if l.strip())
        elif isinstance(raw_header, list):
            ascii_header = tuple(str(l).rstrip() for l in raw_header if str(l).strip())
        else:
            raise ConfigError(f"{source_path}: banner.ascii_header must be a string or list of strings")

        # -- sidebar (htop-style system monitor pane) -------------------------------------------
        raw_sidebar = _strip_doc_keys(data.get("sidebar", {}))
        if not isinstance(raw_sidebar, dict):
            raise ConfigError(f"{source_path}: 'sidebar' must be an object")
        sidebar = dict(DEFAULT_SIDEBAR)
        for k, v in raw_sidebar.items():
            if k in sidebar:
                sidebar[k] = v
        unknown_sidebar = set(raw_sidebar) - set(DEFAULT_SIDEBAR)
        if unknown_sidebar:
            raise ConfigError(f"{source_path}: unknown sidebar key(s): {', '.join(sorted(unknown_sidebar))}")
        sidebar["enabled"] = bool(sidebar["enabled"])
        try:
            sidebar["width"] = int(sidebar["width"])
            sidebar["min_width"] = int(sidebar["min_width"])
            sidebar["refresh_seconds"] = float(sidebar["refresh_seconds"])
        except (TypeError, ValueError):
            raise ConfigError(f"{source_path}: sidebar.width/min_width must be integers, refresh_seconds a number")
        if not (20 <= sidebar["width"] <= 80):
            raise ConfigError(f"{source_path}: sidebar.width must be between 20 and 80")
        if not (60 <= sidebar["min_width"] <= 300):
            raise ConfigError(f"{source_path}: sidebar.min_width must be between 60 and 300")
        if sidebar["refresh_seconds"] <= 0:
            raise ConfigError(f"{source_path}: sidebar.refresh_seconds must be > 0")
        raw_hosts = sidebar["hosts"]
        if not isinstance(raw_hosts, list):
            raise ConfigError(f"{source_path}: sidebar.hosts must be a list")
        hosts: list[dict] = []
        for i, h in enumerate(raw_hosts):
            if not isinstance(h, dict):
                raise ConfigError(f"{source_path}: sidebar.hosts[{i}] must be an object")
            ssh_target = str(h.get("ssh_target", "")).strip()
            if not ssh_target:
                raise ConfigError(f"{source_path}: sidebar.hosts[{i}] is missing 'ssh_target'")
            hosts.append({"name": str(h.get("name", "")).strip() or ssh_target,
                          "ssh_target": ssh_target})
        sidebar["hosts"] = hosts

        # -- aibridge monitor (optional ai-bridge health/quota gauge) ------------------------------
        raw_bridge = _strip_doc_keys(data.get("aibridge_monitor", {}))
        if not isinstance(raw_bridge, dict):
            raise ConfigError(f"{source_path}: 'aibridge_monitor' must be an object")
        bridge = dict(DEFAULT_AIBRIDGE_MONITOR)
        for k, v in raw_bridge.items():
            if k in bridge:
                bridge[k] = v
        unknown_bridge = set(raw_bridge) - set(DEFAULT_AIBRIDGE_MONITOR)
        if unknown_bridge:
            raise ConfigError(f"{source_path}: unknown aibridge_monitor key(s): {', '.join(sorted(unknown_bridge))}")
        bridge["enabled"] = bool(bridge["enabled"])
        bridge["url"] = str(bridge["url"]).strip() or DEFAULT_AIBRIDGE_MONITOR["url"]
        bridge["api_key"] = str(bridge.get("api_key") or "").strip()

        # -- footer (attribution line) ------------------------------------------------------------
        raw_footer = _strip_doc_keys(data.get("footer", {}))
        if not isinstance(raw_footer, dict):
            raise ConfigError(f"{source_path}: 'footer' must be an object")
        footer = {"text": DEFAULT_FOOTER_TEXT, "clickable": False}
        for k, v in raw_footer.items():
            if k in footer:
                footer[k] = v
        unknown_footer = set(raw_footer) - set(footer)
        if unknown_footer:
            raise ConfigError(f"{source_path}: unknown footer key(s): {', '.join(sorted(unknown_footer))}")
        footer["text"] = str(footer["text"]).strip()
        footer["clickable"] = bool(footer["clickable"])

        return cls(
            timezone=timezone,
            paths=paths,
            profiles=tuple(profiles),
            rules=rules,
            quotes=quotes,
            chores_seed=chores_seed,
            chores_default_target=default_target,
            welcome_line_override=welcome_line_override,
            ascii_header=ascii_header,
            sidebar=sidebar,
            aibridge_monitor=bridge,
            footer=footer,
            source_path=source_path,
        )


def load_config(path: Path) -> Config:
    """Load and validate the config file at *path*."""
    path = Path(path)
    if not path.is_file():
        raise ConfigError(
            f"config file not found: {path}\n"
            f"  Copy config.example.json from the kids-kiosk repo to {path} and edit it,\n"
            f"  or point at an existing file with --config PATH or ${CONFIG_ENV_VAR}."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON ({exc})")
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read config ({exc})")
    return Config.from_dict(data, path)