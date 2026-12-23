# kids-kiosk

A friendly family kiosk for Linux. When the computer boots (or when someone
logs out), it shows a welcome screen on the console with:

- the **IRONCORE LABS ASCII header** pinned full-width at the very top,
- a **rotating quote** from your quote pack,
- a **login menu** with one entry per family member,
- an **htop-style system monitor sidebar** (CPU / RAM / load gauges, top
  processes, logged-in sessions) beside the menu — it stacks underneath
  automatically when the terminal is narrower than 100 columns,
- **`*`-masked PINs** (each person enrolls their own secret number on first login),
- **notes & chores** with read receipts ("who confirmed they read it, and when"),
- an **attribution footer** pinned full-width at the bottom,
- and then it hands off to a **real GNOME desktop** for whoever logged in.

Everything personal — names, Linux usernames, PIN rules, chores, quotes —
lives in **one config file**, so this repo never contains your family's data.

## Files in this repo

| File | What it is |
|---|---|
| `kids-kiosk-ui` | The welcome screen itself (Python, runs on a virtual console) |
| `kidskiosk_config.py` | Shared config loader — **must be installed next to the scripts** |
| `kid-note` | Add/list/delete targeted notes & chores |
| `kid-pass` | Check/reset/set per-user PINs |
| `kid-motd` | Manage the rotating quote pack |
| `kid-sysmon` | htop-style system monitor collector for the sidebar (stdlib `/proc` reader; also a standalone CLI) |
| `gnome-kiosk-launch` | Starts/resumes the GNOME session for an allowed user |
| `gdm-idle-reaper`, `gdm-PostSession-Default`, `tty-kiosk-menu` | Optional console/GDM glue scripts |
| `config.example.json` | Template config — copy it, don't edit it in place |
| `quotes/example-*.txt` | Example quote packs — copy one to get started |

## Quick start (beginner friendly)

**1. Install the scripts.** Copy every file below into `/usr/local/bin`
(they must sit together, because the scripts import `kidskiosk_config.py`):

```bash
sudo cp kids-kiosk-ui kidskiosk_config.py kid-note kid-pass kid-motd kid-sysmon \
        gnome-kiosk-launch tty-kiosk-menu /usr/local/bin/
sudo chmod +x /usr/local/bin/{kids-kiosk-ui,kid-note,kid-pass,kid-motd,kid-sysmon,gnome-kiosk-launch,tty-kiosk-menu}
```

**2. Create your config.** Copy the example and edit it for your family:

```bash
mkdir -p ~/.config/kids-kiosk
cp config.example.json ~/.config/kids-kiosk/config.json
nano ~/.config/kids-kiosk/config.json
```

The scripts look for the config in this order:

1. `--config /path/to/config.json` (command-line flag)
2. `KIDS_KIOSK_CONFIG=/path/to/config.json` (environment variable)
3. `~/.config/kids-kiosk/config.json` (default)

**3. Pick a quote pack.** Copy one of the examples into your quotes
directory and point the config at it:

```bash
mkdir -p ~/.config/kids-kiosk/quotes
cp quotes/example-family.txt ~/.config/kids-kiosk/quotes/family.txt
```

(`quotes.active_pack` in the config decides which `*.txt` file in the quotes
directory is used. You can also just run `kid-motd add "..."` — it creates the
active pack file for you.)

**4. Try the tools.**

```bash
kid-motd count          # how many quotes are in the active pack?
kid-note list           # any notes/chores waiting?
kid-pass status         # who has enrolled a PIN yet?
```

**5. Run the kiosk screen** (on a real console/TTY):

```bash
kids-kiosk-ui
```

On first login each person is asked to choose a PIN (typed as `*`). After
that, their PIN unlocks their desktop — or their notes/chores, if any.

## Screen layout

The welcome screen is drawn as three full-width bands:

```
┌───────────────────────────────────────────────────────────────┐
│            IRONCORE LABS ASCII header  (top band)             │
├──────────────────────────────┬────────────────────────────────┤
│  Main kiosk pane             │  System monitor sidebar        │
│   • welcome line + clock     │   • CPU / RAM gauges           │
│   • rotating quote           │   • load average, uptime       │
│   • unread-note alerts       │   • top processes, sessions    │
│   • login menu + prompt      │   (multi-machine via SSH)      │
├──────────────────────────────┴────────────────────────────────┤
│          IRONCore Labs • attribution footer  (bottom band)    │
└───────────────────────────────────────────────────────────────┘
```

- The **header** comes from `banner.ascii_header` (it defaults to the
  IRONCORE LABS figlet).
- The **sidebar** is collected by `kid-sysmon` on a background thread (so key
  input is never blocked) and redrawn in place every `sidebar.refresh_seconds`
  seconds. When the terminal is narrower than `sidebar.min_width` (default
  **100** columns) the sidebar **stacks underneath** the menu instead of
  sitting beside it.
- The **footer** is `footer.text`, pinned to the bottom row. It is plain,
  non-clickable text (`footer.clickable` defaults to `false`).

## The config file, key by key

```jsonc
{
  "timezone": "America/New_York",        // IANA timezone for timestamps
  "paths": {
    "state_dir": "~/.local/share/kids-kiosk",   // notes.json, pins.json, log live here
    "quotes_dir": "~/.config/kids-kiosk/quotes", // one .txt file per quote pack
    "log_dir": "~/.local/share/kids-kiosk/logs"  // optional: session.log + <user>.log (default: <state_dir>/logs)
  },
  "profiles": [                          // one entry per person on the menu
    { "key": "1",                        // the number they press
      "display_name": "Alex",            // what the screen calls them (and the PIN key)
      "target_user": "kids",             // the Linux account their desktop runs as
      "role": "kid",                     // "kid" or "admin" (admins don't read notes)
      "desktop_label": "Kids Desktop" }, // shown next to their name
    ...
  ],
  "rules": {
    "pin_min_digits": 4,                 // PIN length limits
    "pin_max_digits": 6,
    "pin_max_attempts": 3,               // wrong PINs before giving up
    "quote_refresh_seconds": 60,         // how often the quote rotates
    "allow_shell_login": true,           // show the "Shell Login" menu entry?
    "shell_login_key": "5",              // which key triggers it (must not clash)
    "quote_key": "r",                    // which key forces a new quote
    "launcher": "/usr/local/bin/gnome-kiosk-launch",
    "shell_pin_required": true,          // whether a PIN is required for shell login (default: true)
    "shell_idle_timeout_seconds": 180,   // idle timeout in seconds (0 = disabled, default: 180)
  },
  "quotes": {
    "active_pack": "family",             // uses <quotes_dir>/family.txt
    "fallback": "Have an awesome day!"   // shown when the pack is empty/missing
  },
  "banner": {
    // Optional ASCII art shown full-width at the very top (a list of lines,
    // or one multi-line string). Omit the whole section to use the default
    // IRONCORE LABS header.
    "ascii_header": ["+--------------------+", "|  F A M I L Y  KIOSK  |", "+--------------------+"]
  },
  "sidebar": {
    "enabled": true,                     // show the system monitor pane?
    "width": 34,                         // columns reserved for the sidebar
    "min_width": 100,                    // stack it underneath below this terminal width
    "refresh_seconds": 5,                // how often the sidebar refreshes
    "hosts": []                          // extra machines: [{"name": "...", "ssh_target": "..."}]
  },
  "footer": {
    "text": "IRONCore Labs  •  Ricky Lance Poore  •  tekpros@proton.me",
    "clickable": false                   // always false on the TTY kiosk
  },
  "chores": {
    "default_target": "All",
    "seed": [                            // optional: written to notes.json on first run only
      { "target": "All", "text": "Wipe the kitchen table after breakfast" }
    ]
  }
}
```

Notes:

- `target_user` must be a **real Linux account** on this machine. Several
  profiles may share one account (e.g. all kids on a shared `kids` account).
- Changing a `display_name` invalidates that person's PIN (PINs are stored
  per name) — run `kid-pass reset <name>` afterwards, or let them re-enroll.
- `sidebar.hosts` adds other machines to the sidebar. Each entry is
  `{"name": "...", "ssh_target": "user@host"}` and is polled over a
  non-interactive, timeout-guarded SSH connection; unreachable hosts show as
  **OFFLINE** and never block the kiosk.
- Keys starting with `_` in the JSON are ignored (handy for your own notes).

## CLI reference

```bash
# Notes & chores (target is any profile display name, or "All")
kid-note add "Please put dishes in the sink before dinner!"
kid-note add Alex "Please feed the pets before hopping on games!"
kid-note list
kid-note del 2
kid-note clear read     # drop notes that were already read
kid-note clear          # drop everything

# PIN management
kid-pass status
kid-pass set Alex 1234
kid-pass reset Alex
kid-pass reset all

# Shell PIN management (reserved __shell__ key)
kid-pass --shell              # enroll/reset the shell PIN (4-6 digits)
kid-pass reset --shell        # clear the shell PIN

# Shell timeout (kids-kiosk-ui only)
kids-kiosk-ui --shell-timeout SECONDS   # override shell_idle_timeout_seconds

# Quote packs
kid-motd add "Have an awesome Monday!"
kid-motd count
kid-motd list 15
kid-motd preview
kid-motd del 3
kid-motd packs          # list packs, mark the active one

# System monitor (the sidebar's data source)
kid-sysmon              # one-shot machine-readable snapshot of the local host

# Session logs (GNOME login/logout with duration, plus shell logins)
kid-log                 # master session.log (all users)
kid-log Alex            # only Alex's entries (per-user log)
```

Every tool accepts `--config /path/to/config.json` and honors
`KIDS_KIOSK_CONFIG`.

## Where things are stored

| Data | Default location |
|---|---|
| Config | `~/.config/kids-kiosk/config.json` |
| Quote packs | `~/.config/kids-kiosk/quotes/*.txt` |
| Notes/chores | `~/.local/share/kids-kiosk/notes.json` |
| PIN hashes | `~/.local/share/kids-kiosk/pins.json` |
| Error log | `~/.local/share/kids-kiosk/kids-kiosk.log` |
| Session logs | `~/.local/share/kids-kiosk/logs/{session,<user>}.log` (override with `paths.log_dir`) |

All of these can be moved by editing `paths` in the config. Every GNOME login
and logout (with session duration) and every shell login is appended to both the
master `session.log` and the per-user `<user_slug>.log` under `paths.log_dir`.

## Security notes

- PINs are stored as **salted SHA-256 hashes** (`salt = display name`), never
  in plain text. A kiosk PIN is a convenience gate for kids, **not** real
  system security — don't reuse your real account passwords as PINs.
- **Never commit** `config.json`, `pins.json`, `notes.json`, or real quote
  packs. The provided `.gitignore` already blocks them; only
  `config.example.json` and `quotes/example-*.txt` are meant to be committed.
- `gnome-kiosk-launch` only accepts `target_user` values listed in the config.
  Use `gnome-kiosk-launch --check <user>` to validate without side effects.

## Running the tests

The test suite is fully isolated: it builds a scratch environment under
`~/.local/share/ai-bridge-diag/kids-kiosk-test-env/` (override with
`KIDS_KIOSK_TEST_ENV`) and never touches `/etc`, systemd, or your real
`~/.config/kids-kiosk`.

```bash
python3 -m unittest discover -s tests -v
```

## License

GPL-3.0-or-later