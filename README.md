# homebridge-chromecast

Homebridge plugin that turns a Chromecast with Google TV into a HomeKit TV, so that the iPhone
Control Center remote drives it: arrows, OK, back, home, play/pause and volume.

It also ships an optional script that wakes an LG TV through HDMI-CEC, for TVs that ignore
Wake-on-LAN over Wi-Fi.

Why: HomeKit has no Chromecast support, and the Google Cast protocol used by most Chromecast
integrations cannot send navigation keys. The Android TV Remote protocol can, and iOS shows its
Control Center remote for any HomeKit TV.

## How it works

```
iPhone remote ──HomeKit──> Homebridge (index.js) ──HTTP, 127.0.0.1:5052──> bridge/chromecast-bridge.py ──Android TV Remote──> Chromecast

homebridge-webos-tv ──Wake-on-LAN packet, 127.0.0.1:9──> bridge/cec-wake.py ──Cast: start, then quit an app──> Chromecast ──HDMI-CEC──> TV
```

- `index.js` is the Homebridge plugin. It publishes the TV accessory, forwards each key press to
  the bridge, and polls the bridge every 10 s to follow the power state.
- `bridge/chromecast-bridge.py` keeps the Android TV Remote connection open
  ([androidtvremote2](https://github.com/tronikos/androidtvremote2)), finds the Chromecast by
  name on the local network even when its IP address changes, and serves a small HTTP API on
  `127.0.0.1:5052`.
- `bridge/cec-wake.py` (optional) waits for the Wake-on-LAN packet that
  [homebridge-webos-tv](https://github.com/merdok/homebridge-webos-tv) sends, then starts and
  quits a Cast app: the Chromecast turns the TV on through HDMI-CEC.

## Requirements

- Homebridge 1.6 or 2.x, Node.js 22 or later.
- Python 3.11 or later for the bridge (tested with 3.14), with the packages of
  `bridge/requirements.txt`.
- A Chromecast with Google TV on the same local network as the Homebridge host, with mDNS
  working between them.
- For the CEC wake: homebridge-webos-tv, and HDMI-CEC enabled on the TV (SIMPLINK on LG).

Tested with one Chromecast with Google TV and an LG 49UH603V, on macOS and Ubuntu hosts.

## Installation

The plugin is not published on npm. Install it from a clone, in the Homebridge storage
directory (`/var/lib/homebridge` with the official Linux package):

```sh
git clone https://github.com/TheBenBenJ/homebridge-chromecast.git
cd /var/lib/homebridge && npm install /path/to/homebridge-chromecast
```

Set up and start the bridge, with the Chromecast's name as shown in the Google Home app:

```sh
cd /path/to/homebridge-chromecast
python3 -m venv venv
venv/bin/pip install -r bridge/requirements.txt
venv/bin/python bridge/chromecast-bridge.py "Living Room TV"
```

Pair it once, while the bridge runs:

```sh
curl -X POST 127.0.0.1:5052/association -d '{}'                 # a code appears on the TV
curl -X POST 127.0.0.1:5052/association -d '{"code":"ABC123"}'  # the code shown
```

The pairing certificate is stored in `~/.homebridge/chromecast` (home directory of the user
running the bridge), outside the repository, and reused at every start.

Then add the platform to Homebridge's `config.json` and restart Homebridge:

```json
{
  "platform": "Chromecast",
  "nom": "Chromecast"
}
```

| Key | Default | Meaning |
| --- | --- | --- |
| `nom` | `Chromecast` | Name of the TV in the Home app ("nom" is French for "name"). It also defines the accessory identity: changing it makes HomeKit see a new TV. |

The TV is published as its own accessory, outside the Homebridge bridge: add it in the Home app
with the Homebridge setup code.

### Optional: wake the TV through HDMI-CEC

```sh
venv/bin/python bridge/cec-wake.py <TV MAC address> "<Chromecast name>"
```

and set `"broadcastAdr": "127.0.0.1"` in the homebridge-webos-tv configuration, so that its
wake packet reaches the script. The script listens on UDP port 9: on Linux it needs root or the
`CAP_NET_BIND_SERVICE` capability.

### Optional: a box that sleeps deeply

Some Android TV boxes (seen on a Xiaomi one) leave the network as soon as they sleep, whatever their settings:
neither script finds them any more. Give the box's own Wi-Fi MAC address as last argument, and both scripts wake
it up with Wake-on-LAN packets first:

```sh
venv/bin/python bridge/chromecast-bridge.py "<Chromecast name>" <Chromecast MAC address>
venv/bin/python bridge/cec-wake.py <TV MAC address> "<Chromecast name>" <Chromecast MAC address>
```

### Optional: bring a Bluetooth soundbar back

Some boxes do not always reconnect to their Bluetooth soundbar when they wake up, or lose it while they stay on. With
the start of its Bluetooth name as last argument, the bridge checks it at each power on of the box, then every 15 s until
the box turns off:

```sh
venv/bin/python bridge/chromecast-bridge.py "<Chromecast name>" <Chromecast MAC address> "<soundbar name>"
```

1. The box gets 10 s to connect by itself (if already connected, recent `A2DP start request failed` errors trigger a
   power cycle directly, since a frozen soundbar can keep the link open).
2. Its Bluetooth is restarted, which makes Android call its last audio device (the box's remote drops for a moment).
3. Still silent: up to 5 power cycles in a row (no cooldown), until the soundbar recovers or the box is turned off and
   on again. The plugin logs `Soundbar power cycle requested`; a homebridge-dummy switch with a `LOG` condition on that
   line can then drive a smart plug, through a HomeKit automation.
4. If the soundbar asks to pair again after a restart, its `Associer`/`Pair` prompt is confirmed automatically; if the
   box lost the bond altogether, the bridge opens `AddAccessoryActivity`, power cycles once if needed, and pairs it.

It needs `adb` and `avahi-browse` on the host, and wireless debugging on the box, paired once with the account that
runs the bridge (developer options, pair with a code):

```sh
adb -L localfilesystem:$HOME/.homebridge/chromecast/adb.sock pair <address>:<pairing port> <code>
adb -L localfilesystem:$HOME/.homebridge/chromecast/adb.sock kill-server
```

Android forgets a pairing unused for 7 days, unless `settings put global adb_allowed_connection_time 0` was run in an
adb shell. Each attempt prints one `soundbar: ...` line with its outcome.

A soundbar lost while the box is on gets 20 s to come back by itself before the steps above. All of it goes through one
adb connection, kept open until the box turns off, because Android shows « Wireless debugging connected » on the TV at
each new one. To hide that message for good (10 years; `cmd notification unsnooze` shows it again):

```sh
adb shell "cmd notification snooze --for 315360000000 '-1|android|62|null|1000'"
```

### Optional: a box that shuts itself down

A Xiaomi box (MiTV-AFMU0, Android 14) counts how many times it was turned off since it started. The 30th time it shuts
down instead of sleeping: no Wake-on-LAN packet, hence no HomeKit button, turns it on again, only its own remote. Its
log then says `sys.boot.reason: shutdown,max_str_count_shutdown`.

Give an hour (0 to 16) as last argument, and the bridge counts too, then restarts the box within the 8 hours that
follow, once it was turned off 20 times:

```sh
venv/bin/python bridge/chromecast-bridge.py "<Chromecast name>" <Chromecast MAC address> "<soundbar name>" 4
```

It restarts only a box that is off: one that is on is looked at again every 20 minutes. A restart that fails is tried
again the next night. HDMI-CEC is off meanwhile, so that the TV stays off; if the box stops answering before it is on
again, the bridge tries again every 20 minutes. It needs adb on the box, set up as for the soundbar above. Android turns
wireless debugging off at each restart: something on the box has to turn it on again, such as
[airplay-chromecast](https://github.com/TheBenBenJ/airplay-chromecast), otherwise the bridge loses adb.
Each try prints one `night restart: ...` line.

### Optional: play a video or a channel

`POST /lancer` turns the box on, then plays a YouTube video or a channel of the TiviMate favourites, found by the start
of its name among the first lines of the favourites. A homebridge-dummy switch can run it, hence a HomeKit scene:

```sh
curl -X POST 127.0.0.1:5052/lancer -d '{"video": "<id, 11 characters>"}'
curl -X POST 127.0.0.1:5052/lancer -d '{"chaine": "<channel name>"}'
```

With `"delai": <seconds>` (60 at most), YouTube Music then YouTube open at once and the video starts when the delay is over: it then
follows its link by about 1 s, which makes it possible to start another TV at the same time.

It needs adb on the box, set up as for the soundbar above. The channel takes about 30 s: TiviMate accepts no link, so
the bridge starts it afresh and reads its screen to find its way. Each launch prints one `playback: ...` line.

### Running as services

Both scripts must run permanently and be restarted when they exit: the bridge exits on purpose
after 5 minutes without the Chromecast, so that the restart looks it up again. A systemd unit for
the bridge can look like this:

```ini
[Unit]
Description=Chromecast bridge for homebridge-chromecast
After=network-online.target
Wants=network-online.target

[Service]
User=homebridge
Environment=HOME=/var/lib/homebridge
ExecStart=/path/to/venv/bin/python /path/to/homebridge-chromecast/bridge/chromecast-bridge.py "Living Room TV"
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

The wake service is the same with `bridge/cec-wake.py <TV MAC address> "<Chromecast name>"` and
`AmbientCapabilities=CAP_NET_BIND_SERVICE`. On macOS, use a launchd agent with `KeepAlive`.

In the author's installation both run as services on the home server: see the home-server
repository (`docs/operations.md`).

## Operations and troubleshooting

- `curl -s 127.0.0.1:5052/etat` shows the bridge state:
  - `{"etat": "ok", "allume": true, ...}`: connected (`allume` means on);
  - `a_associer`: pairing needed (first start, or pairing removed on the Chromecast): run the two
    pairing commands again;
  - `injoignable`: the Chromecast is not found or does not answer: check that it is powered and
    on the same network as the host, and that mDNS reaches the host.
- Each key press is logged by Homebridge as `iPhone remote key <number>: <key>`.
  `Bridge unreachable (...)` means the bridge is not running.
- The power state in the Home app follows the bridge every 10 s.
- After an IP change the bridge finds the Chromecast again by name, at the latest 5 minutes
  after the connection was lost (it exits and its service restarts it).
- The wake script prints `TV woken up by the Chromecast`, `Chromecast not found` or
  `wake failed: ...`. It reacts at most once every 30 s, only to packets sent from 127.0.0.1
  that carry the configured MAC address.

## Security

- The bridge has no authentication and listens on 127.0.0.1 only. Never expose port 5052:
  anyone reaching it could send keys or pair another remote.
- `cert.pem` and `key.pem` in `~/.homebridge/chromecast` are this remote's credentials for the
  Chromecast. Keep them out of any repository.
- The adb pairing key (`~/.android/adbkey`) gives a shell on the box. The adb server of the soundbar check listens on
  a socket in a private folder, never on a TCP port that other local accounts could reach.
- The wake script listens on UDP port 9 on all interfaces (see the design decisions below), but
  only acts on a wake packet for the configured MAC address sent from 127.0.0.1.
- The repository holds no address, MAC address or device name: they are passed as arguments or
  set in `config.json`.

## Design decisions

- **A HomeKit TV.** It is the only accessory type for which iOS shows its Control Center remote.
  The Home app only handles a TV properly when it is published as its own accessory, outside the
  Homebridge bridge, so it is added separately with the setup code.
- **A Python bridge.** The Cast protocol can launch media but cannot send navigation keys; the
  Android TV Remote protocol can. androidtvremote2 is a maintained implementation of it, also
  used by Home Assistant, so the plugin delegates to a small Python process instead of
  reimplementing the pairing and the protocol in Node.js. The bridge keeps one connection open,
  which makes key presses immediate.
- **Loopback HTTP without authentication.** Plugin and bridge run on the same host, and binding
  to 127.0.0.1 keeps the API private without managing a secret.
- **The Chromecast is found by name, not by IP address.** DHCP can give it a new address.
  androidtvremote2 reconnects on its own, but always to the same address, so after 5 minutes
  without the Chromecast the bridge exits and its service manager restarts it, which runs the
  lookup again. This is simpler than rebuilding the connection inside the running process.
- **Power is a toggle, followed by polling.** The remote protocol only has a power toggle key.
  The plugin sends it only when HomeKit asks for the opposite of the known state, and polls the
  bridge every 10 s so that the known state follows the physical remote.
- **A sleeping box counts as off.** With its MAC address configured, unreachable means asleep, so the plugin shows
  it off and sends the power key again; the bridge then wakes the box, reconnects, and presses the wake key
  until it says it is on. The packets go on until then: the box falls asleep again within a second or two, even
  with a key waiting.
- **The bridge keeps its own count of the times off.** The box gives its count nowhere, and refuses to change its limit
  without root. A count that is too high only brings the next restart forward.
- **adb to start an app.** The box's remote service opens links only, and no longer starts an app by its name
  (`market://launch`, removed by Google in 2026). TiviMate 6 declares no link at all, and starts on the last channel or
  on its guide, in the last group used: the bridge reads the screen instead of typing keys blindly. Playback and the
  soundbar check run at the same time after a wake-up, so each has its own adb server.
- **Relative volume, and Info opens Home.** The protocol has volume up, down and mute keys but
  no absolute volume, hence relative control (the iPhone volume buttons while the remote is
  open). HomeKit defines no Home key, so Info (and Exit) open the Google TV home screen.
- **French names kept in the contracts.** The HTTP paths, JSON fields and values (`/etat`,
  `/touche`, `allume`, `a_associer`...) and the `nom` config key come from the first version.
  They are shared by the plugin, the bridge and existing configurations, and `nom` also seeds
  the accessory UUID: renaming it would make HomeKit see a new TV and lose its room, scenes and
  automations. `name` is not accepted as an alias either, because Homebridge already uses a
  platform's `name` as its log prefix and an existing configuration may contain one. The Home
  app names ("Son", the speaker) and the pairing error messages are French on purpose: they are
  read by the user.
- **Waking the TV through the Chromecast.** Over Wi-Fi the LG TV ignores Wake-on-LAN (tested on
  2026-10-30). Starting a Cast app makes the Chromecast wake the TV through HDMI-CEC, and quitting
  it right away leaves the TV on. An app that is already open does not trigger CEC again, so it
  is quit first. Pointing homebridge-webos-tv's `broadcastAdr` to 127.0.0.1 redirects its usual
  wake packet to the script, without changing that plugin.
- **Port 9 on all interfaces, filtered by sender.** macOS refuses to bind 127.0.0.1:9 without
  root but accepts 0.0.0.0:9; checking the sender keeps the trigger local. The 30 s cooldown
  absorbs the packets that homebridge-webos-tv repeats until the TV answers.
- **Every Cast object is disconnected after use.** Otherwise pychromecast's thread outlives the
  discovery and loops on an exception: on 2026-10-30 this filled 38 GB of logs.
- **Pairing data lives outside the repository**, so that deploying new code never touches it.

## Bridge HTTP API

The plugin is the main client; `POST /lancer` is for a command of the Homebridge host. Names are French and part of the contract (see above).

| Request | Body | Answer |
| --- | --- | --- |
| `GET /etat` | | `{"etat": "ok", "allume", "app", "volume", "muet"}`, or `{"etat": "a_associer"}` (pairing needed), or `{"etat": "injoignable"}` (unreachable; with `"allume": false` when the MAC address is configured: asleep). With a soundbar, plus `"resets_barre"`: the power cycles requested since the bridge started |
| `POST /touche` | `{"touche": "<key>"}` | `{"ok": true}` when sent and connected; 400 for an unknown key |
| `POST /lancer` | `{"video": "<YouTube id>"}` (and `"delai"`, in seconds) or `{"chaine": "<start of a TiviMate favourite's name>"}` | `{"ok": true}` when the launch starts, `{"ok": false}` when another one is in progress; 400 for an invalid body |
| `POST /association` | `{}` shows a code; `{"code": "ABC123"}` completes the pairing | `{"ok": true}`, or `{"ok": false, "erreur": "<message>"}` |

Keys: `haut`, `bas`, `gauche`, `droite` (arrows), `ok`, `retour` (back), `accueil` (home),
`lecture` (play/pause), `muet` (mute), `plus` and `moins` (volume), `marche` (power).

## License

MIT, see [LICENSE](LICENSE).
