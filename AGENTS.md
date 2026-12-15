# AGENTS.md — homebridge-chromecast

Quick reference for coding agents working in this repository. Rules: [`CLAUDE.md`](CLAUDE.md); setup and behaviour: [`README.md`](README.md).

## Layout

| Path | Role |
|---|---|
| `index.js` | The plugin: `ChromecastPlatform` publishes the television (remote keys, volume, power, one input) and follows its state. |
| `bridge/chromecast-bridge.py` | Local HTTP bridge (`/touche`, `/etat`, pairing) holding the Android TV Remote connection. |
| `bridge/cec-wake.py` | HDMI-CEC wake-up helper. |
| `bridge/requirements.txt` | Pinned Python dependencies of the bridge. |
| `config.schema.json` | Settings shown in the Homebridge UI. |
| `test/plugin.test.js` | Offline tests (`node --test`): fake HomeKit, fake bridge, mock clock. |
| `biome.json`, `pyproject.toml` | Lint and format rules (Biome 2.6.8 through `npx`; Ruff for the bridge). |
| `.github/workflows/ci.yml` | Checks, then promotion of `main` to `production`. |

## Verification Commands

```sh
npx --yes @biomejs/biome@2.6.8 check .
node --test
python3 -m py_compile bridge/*.py && ruff check bridge && ruff format --check bridge
```

## Deployment

A green push to `main` moves `production`, which the home server's deployer pulls and applies. Every development goes through a pull request; agents merge after applicable checks without human approval.

Agents use one dedicated branch and pull request per development, link the ticket and checks, and never push directly to `main` or `production`. Merge after applicable checks without asking for human approval (Benjamin, 15/12/2026). If CI explicitly skips all changed paths, record the skipped CI and run local checks.
