# AGENTS.md — homebridge-chromecast

Quick reference for coding agents working in this repository. Rules: [`CLAUDE.md`](CLAUDE.md); setup and behaviour: [`README.md`](README.md).

## Layout

| Path | Role |
|---|---|
| `index.js` | The plugin: `ChromecastPlatform` publishes the television (remote keys, volume, power, one input) and follows its state. |
| `bridge/chromecast-bridge.py` | Local HTTP bridge (`/touche`, `/etat`, pairing) holding the Android TV Remote connection. |
| `bridge/cec-wake.py` | HDMI-CEC wake-up helper. |
| `bridge/wake_on_lan.py` | Keeps a deeply sleeping box awake with repeated Wake-on-LAN packets, for both scripts. |
| `bridge/box_shell.py` | adb shell of the box (private adb server, current port found through avahi). |
| `bridge/playback.py` | `POST /lancer`: starts a YouTube video or a TiviMate channel, reading the screen on the way. |
| `bridge/soundbar.py` | Brings the box's Bluetooth soundbar back at power on and while the box stays on, over one adb connection; asks the plugin for a power cycle as last resort. |
| `bridge/soundbar_pairing.py` | Confirms the soundbar's pairing dialog and re-pairs it through `AddAccessoryActivity` when unbonded. |
| `bridge/night_restart.py` | Counts the times the box is turned off and restarts it by night, before its firmware shuts it down. |
| `bridge/requirements.txt` | Pinned Python dependencies of the bridge. |
| `config.schema.json` | Settings shown in the Homebridge UI. |
| `test/plugin.test.js` | Offline tests (`node --test`): fake HomeKit, fake bridge, mock clock. |
| `test/test_bridges.py` | Offline tests of the Python bridges, with stubbed dependencies. |
| `biome.json`, `pyproject.toml` | Lint, format and type rules (Biome 2.6.8 through `npx`; Ruff and strict mypy for the bridge). |
| `.github/workflows/ci.yml` | Checks, then promotion of `main` to `production`. |

## Verification Commands

```sh
npx --yes @biomejs/biome@2.6.8 check .
node --test
python3 -I test/test_bridges.py
python3 -m py_compile bridge/*.py && ruff check bridge test && ruff format --check bridge test && mypy bridge
```

## Deployment

A green push to `main` moves `production`, which the home server's deployer pulls and applies. Every development goes through a pull request; agents merge after applicable checks without human approval.

Agents use one dedicated branch and pull request per development, link the ticket and checks, and never push directly to `main` or `production`. Merge after applicable checks without asking for human approval (Benjamin, 15/12/2026). If CI explicitly skips all changed paths, record the skipped CI and run local checks.
