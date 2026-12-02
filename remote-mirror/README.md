# Remote mirror

A web page with the TV's screen and a remote control, for helping someone in another home. `mirror.py`
captures the screen over ADB about once a second while the page is open and sends remote keys with
`input keyevent`. `tailscale serve` publishes the page to your tailnet only.

This folder is not part of the upstream project. AGENTS.md routes remote-control and network tools out
of the core, so leave `remote-mirror/` out of any pull request to Gathin23/cleanyourtv.

| What | How |
|---|---|
| Picture | `screencap -p` on the TV, pulled and sent as a JPEG (1280 px wide when Pillow is installed, otherwise the PNG). About one picture a second, not video. |
| Keys | Up, Down, Left, Right, OK, Back, Home, Menu, Vol −/+, Mute, Play/Pause, Input, Settings, Wake screen. No Power: a TV switched off over ADB often drops its network, and then only someone in the room can bring it back. |
| Text | A box that types into the focused search field (`input text`, plain ASCII, up to 100 characters). |
| Idle | Nothing is captured while no page is open; capturing stops 30 s after the last page goes away. |
| Log | Each key press and text entry is printed with the Tailscale login of whoever sent it. |

## Where it runs

`mirror.py` needs ADB access to the TV. Tailscale needs to run only on the machine that serves the page.
The two setups in [docs/REMOTE.md](../docs/REMOTE.md) both work:

- **A helper device in their home** (a Raspberry Pi or another always-on machine on the TV's network).
  `mirror.py` reaches the TV at its local address, e.g. `TV_HOST=192.168.1.50`. Only the web page crosses
  the tailnet, and the helper needs Tailscale but no subnet route. This is the better setup for permanent use.
- **Tailscale on the TV** (REMOTE.md option A). `mirror.py` runs on any always-on machine in your tailnet,
  with `TV_HOST=100.x.y.z`. ADB then crosses the tailnet as well.

## Setup

On the machine that runs it, with this repository checked out:

```bash
python3 -m venv tools/venv
tools/venv/bin/pip install -r tools/requirements.txt -r tools/requirements-perf.txt   # perf adds Pillow, for JPEG
TV_HOST=192.168.1.50 tools/venv/bin/python -I tools/tv.py --probe   # someone at the TV accepts "Allow USB debugging?"
```

At that prompt, they tick **Always allow from this computer**. The key that was authorized is
`tools/adbkey/`, so run the mirror from the same checkout, as the same user.

Run the mirror and publish it:

```bash
TV_HOST=192.168.1.50 tools/venv/bin/python -I remote-mirror/mirror.py
tailscale serve --bg 8765
```

Open `https://<machine name>.<tailnet name>.ts.net/` from any device in your tailnet. The first
`tailscale serve` asks you to turn on HTTPS certificates for the tailnet if they are off.
`tailscale serve status` shows what is published, and `tailscale serve reset` stops publishing it.
**Never use `tailscale funnel`**: that would put the TV's remote on the public internet.

Options: `--port` (8765), `--interval` seconds between pictures (1.0), `--width` JPEG width (1280; 0 sends
the PNG), `--idle` seconds (30), `--allow-host NAME` for a Host name other than localhost and `*.ts.net`.

To keep it running on a Raspberry Pi, use `/etc/systemd/system/tv-mirror.service`:

```ini
[Unit]
Description=TV mirror for remote assistance
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/cleanyourtv
Environment=TV_HOST=192.168.1.50
ExecStart=/home/pi/cleanyourtv/tools/venv/bin/python -I remote-mirror/mirror.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Then run `sudo systemctl enable --now tv-mirror`. The `tailscale serve --bg` setting survives reboots on its own.

## What stays open

The mirror only works while ADB stays on, which is the opposite of what [PROMPT.md](../PROMPT.md) and
[docs/REMOTE.md](../docs/REMOTE.md#afterwards) do at the end of a cleanup. Know what that leaves:

- **Port 5555 on their home network.** ADB there is unencrypted, and full control of the TV. Every
  connection still needs a key the TV has authorized. A new computer makes the TV show "Allow USB
  debugging?", so tell the person at the TV to press Back on any such prompt they did not expect.
- **Everyone who can open the page can work the TV.** Restrict the serving machine in your tailnet's
  access controls to your own devices. The server listens on 127.0.0.1 only. It refuses a Host header
  other than localhost or `*.ts.net`, and key presses that lack the page's own header, so another website
  open in your browser cannot press keys.
- **Port 5555 may not survive a reboot.** Opened with `adb tcpip 5555`, it usually closes at the next
  reboot (REMOTE.md). A TV with a Network debugging switch in Developer options usually keeps it open.
  Try one reboot before you rely on it.
- **Wireless debugging** (`TV_ADB_BINARY`, [tools/native-adb.md](../tools/native-adb.md)) is encrypted and
  works with the mirror, but its port changes each time it starts. That makes it a choice for one session,
  not for unattended use.

When remote help is no longer needed, run `tailscale serve reset`, stop the service and close ADB as in
[REMOTE.md, Afterwards](../docs/REMOTE.md#afterwards).

## Limits

- Live TV, HDMI inputs and some streaming apps (Netflix) capture empty or black; the page says so, and the
  keys still work.
- Each picture costs the TV a `screencap` (1-2 s of CPU on a 1 GB set), only while the page is open.
- A remote button that the TV handles through an accessibility helper may not react to an injected key
  the way it does to the real remote (AGENTS.md).

## Tests

```bash
tools/venv/bin/python -m unittest discover -s remote-mirror -v
```

The tests run against a fake TV. On a real one, it has not been tried yet.
