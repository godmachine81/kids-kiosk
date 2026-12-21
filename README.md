# kids-kiosk

Zero-GDM (`~2 MB` idle RAM) Linux virtual-console (`agetty` / `systemd`) family kiosk and chore board with per-user `*`-masked 4-digit PIN enrollment, targeted chores/notes with read receipts, 240+ rotating presets, and direct Wayland GNOME session launching (`dbus-run-session gnome-session`) for both the shared `kids` desktop (`James`, `Maddy`, `Michael`) and `Dad` (`godmachine81`).

## How It Works

- **Zero Display Manager Overhead:** Runs directly on `tty1`–`tty6` in `multi-user.target` with `gdm.service` completely disabled—saving ~450 MB of RAM at idle and returning straight to the welcome screen when anyone logs out of GNOME.
- **Per-User `*`-Masked PINs:** `[1] James`, `[2] Maddy`, `[3] Michael`, and `[4] Dad` each enroll a personal 4-digit PIN on first login (displaying `*` for each digit typed, stored as salted SHA-256 hashes in `/var/lib/kids-kiosk/pins.json`).
- **Targeted Notes With Read Receipts:** Notes assigned to a specific kid (`kid-note add Maddy "..."`) only show and mark as read when that exact kid unlocks with their PIN, recording who confirmed and the exact timestamp.

## CLI Reference (`kid-note`, `kid-pass`, `kid-motd`)

```bash
# Notes & Chores
kid-note add "Please put dishes in the sink before dinner!"
kid-note add Michael "Please feed the pets before hopping on games!"
kid-note list
kid-note del 2
kid-note clear read
kid-note clear

# PIN Management
kid-pass status
kid-pass reset James
kid-pass reset all
kid-pass set Maddy 1234

# Rotating Quotes & Presets
kid-motd add "James, Maddy & Michael: Have an awesome Monday!"
kid-motd count
kid-motd preview
kid-motd list 15
kid-motd del 241
```

## License

GPL-3.0-or-later
