# Getting started

Setting up an FMlink station on a new computer, from a bare Linux install
to a working web page. For more on leveling the audio, the results so far
and troubleshooting on the air, see fmlink's
[RADIO_SETUP.md](https://github.com/md-thomas/fmlink/blob/main/RADIO_SETUP.md).

> **A station transmits.** Use a clear frequency and low power, and run it
> only where you are licensed to. Station identification and band-plan rules
> are your responsibility; FMlink frames are not encrypted.

## What you need

- **A computer running Linux.** Tested on Ubuntu 24.04 (Python 3.12) and
  Raspberry Pi OS / Debian 13 on a Raspberry Pi 5 (Python 3.13). Python
  3.11 or newer is required. Windows and macOS are not supported.
- **An FM radio** (an HT works well) and **a USB audio/PTT interface**:

  | Interface | How it keys the radio | Permission needed (step 4) |
  |---|---|---|
  | AIOC | serial DTR (`/dev/ttyACM*`) | `dialout` group |
  | Digirig | serial RTS (`/dev/ttyUSB*`) | `dialout` group |
  | TOADs Digital Interface | CM108 GPIO3 (`/dev/hidraw*`) | a udev rule + `plugdev` group |
  | SignaLink | VOX - keys itself from the audio | none |

  A laptop's headphone jack and Bluetooth KISS TNCs do not work - see
  [RADIO_SETUP.md](https://github.com/md-thomas/fmlink/blob/main/RADIO_SETUP.md#what-you-need).
- A network connection for the install (the station itself needs none,
  except to reach its web page).

Without a radio you can still install everything and run two stations
against each other over the simulator (step 10).

## The quick way: install.sh

Once you've cloned this repo (step 2 still has to happen by hand - it's
what gets you `install.sh`), it does steps 1-4, 7 and 9 for you: system
packages, the sibling repos, the venv, PTT permission for every interface
type, `station.env`, and optionally the systemd service. Safe to re-run,
e.g. after a `git pull`:

```bash
./install.sh
```

Then do steps 5 and 6 (they need the radio connected), log out and back
in if it says so, and start the station (step 8). Or do each step by
hand, or read on to understand what it did.

## 1. System packages

```bash
sudo apt update
sudo apt install git python3-venv python3-numpy python3-scipy python3-serial alsa-utils
```

numpy and scipy come from the system so nothing has to be compiled (this
matters on a Pi). `alsa-utils` provides `arecord`/`aplay` and `alsamixer`.

## 2. Get the code

The three repos live side by side; the web interface finds the other two
as its neighbours.

```bash
mkdir -p ~/Projects && cd ~/Projects
git clone https://github.com/md-thomas/fmlink.git
git clone https://github.com/md-thomas/ota_sim.git
git clone https://github.com/md-thomas/fmlink_web.git
```

| Repo | What it is |
|---|---|
| `fmlink` | The modem, link layer, station (`ota_station.py`), KISS TNC and radio tools |
| `ota_sim` | The over-the-air simulator; the web interface needs it present even on a radio |
| `fmlink_web` | This repo: the browser interface for one station |

Elsewhere than `~/Projects/<repo>`? Set `FMLINK_SRC` and `OTA_SIM_SRC` to
the checkouts' paths.

## 3. The Python environment

```bash
cd ~/Projects/fmlink_web
python3 -m venv --system-site-packages .venv   # reuses numpy/scipy/pyserial
.venv/bin/pip install -e '.[test]'
```

This installs FastAPI and uvicorn 0.54 or newer into `.venv` (the older
uvicorn some distributions ship breaks the live updates). Nothing needs
Node: the built page is in the repo.

## 4. Permission to key the radio

Without this, the station runs but never transmits: PTT silently fails to
key, logged as `[radio tx error] ... - burst NOT sent`. After changing
your groups, **log out and back in** (or reboot).

**AIOC or Digirig** - the serial PTT port belongs to the `dialout` group:

```bash
sudo usermod -aG dialout $USER
```

(For the current plug-in only, as a one-off: `sudo chmod a+rw
/dev/ttyACM0`, resets on replug.)

**TOADs** - its PTT is a GPIO pin reached through `/dev/hidraw*`, which
is root-only. A udev rule gives the `plugdev` group access, now and after
replugging:

```bash
echo 'SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0d8c", ATTRS{idProduct}=="0012", MODE="0660", GROUP="plugdev"' \
    | sudo tee /etc/udev/rules.d/70-toads-ptt.rules
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=hidraw
sudo usermod -aG plugdev $USER
```

**SignaLink** - nothing to do: it keys itself off the transmitted audio.

## 5. Check the interface is found

Plug in the interface, then:

```bash
cd ~/Projects/fmlink
./radio_stations.py
# aioc       audio hw:CARD=AllInOneCable,DEV=0   PTT DTR usb-AIOC_All-In-One-Cable_...
./interface_test.py info      # the detected interface and its mixer settings
```

It finds each interface by its USB IDs, so it doesn't matter which USB
port it is in. To confirm PTT really keys the radio (step 4), with a
dummy load or a clear frequency - **this transmits**, and asks first:

```bash
./interface_test.py ptt       # keys for 5 s, silent; watch the radio's TX light
```

Stop any running station before using `interface_test.py`: the station
holds the interface's audio device.

## 6. Set the receive level

Do this on each station before its first run, and again after changing
the radio's volume or replugging anything. Open the radio's squelch so it
hisses, then run:

```bash
./level_meter.py
```

and turn the radio's volume until it says the level is good (hiss around
-15 dBFS). The details (Digirig AGC, transmit level, the mixer settings)
are in
[RADIO_SETUP.md](https://github.com/md-thomas/fmlink/blob/main/RADIO_SETUP.md#audio-setup-and-leveling).

## 7. Set this station's defaults (optional)

So a plain `./run.sh` (or a restart) always starts this station the same
way, without retyping its arguments every time:

```bash
cd ~/Projects/fmlink_web
cp station.env.example station.env
```

Edit `station.env`'s `RUN_ARGS` for this station's own `--station-id`,
`--dst`, `--radio`/`--sim-host`, `--tx-level`, etc. It's gitignored - each
station's ID is different. Any arguments given on the command line override
it entirely rather than merging with it.

Settings changed later from the web UI (the Settings panel) are saved to
`settings.json` and restored automatically on every restart, taking
priority over `station.env`/the command line from then on - so once you've
set something in the UI, it's the one you don't need to keep re-setting.

## 8. Run it

```bash
./run.sh --station-id <callsign>-1 --dst <callsign>-2 --radio --tx-level 0.6
```

or, with `station.env` set up:

```bash
./run.sh
```

Use your own callsign for `--station-id` and the other station's for
`--dst`; the other station runs the same command with the two swapped.
Then open `http://<this computer's name or address>:8080` from any
browser on the network. Ctrl-C stops it. `./run.sh --help` lists every
option; see the [README](README.md) for the API and more.

**Anyone on your network can open the page and transmit** - there's no
password. Add `--host 127.0.0.1` to keep it to this computer.

## 9. Run it as a systemd user service (optional)

`install.sh` offers to do this step too. So it starts on boot/login and
restarts itself if it ever crashes, instead of needing a terminal open
running `./run.sh`. Needs step 7 (`station.env`) done first - the
service runs a bare `./run.sh`, with no arguments of its own:

```bash
mkdir -p ~/.config/systemd/user
sed "s#%INSTALL_DIR%#$(pwd)#" systemd/fmlink-station.service.example \
    > ~/.config/systemd/user/fmlink-station.service
systemctl --user daemon-reload
systemctl --user enable --now fmlink-station.service
loginctl enable-linger $USER   # keep it running after you log out
```

Check it with `systemctl --user status fmlink-station` and
`journalctl --user -u fmlink-station -f`. `systemctl --user restart
fmlink-station` restarts it (e.g. after `git pull`); `systemctl --user
stop fmlink-station` to run `./run.sh` by hand instead.

## 10. Try it without a radio (optional)

Two stations on one computer, talking over the simulator. In three
terminals:

```bash
cd ~/Projects/ota_sim && python3 -m ota_sim.simulator --channel fm --port mic
cd ~/Projects/fmlink_web && ./run.sh --station-id TEST-1 --dst TEST-2 --sim-host 127.0.0.1
cd ~/Projects/fmlink_web && ./run.sh --station-id TEST-2 --dst TEST-1 --sim-host 127.0.0.1 --port 8081
```

Open `http://localhost:8080` and `http://localhost:8081`, and send a
message from one page to the other. (Start the simulator from inside the
`ota_sim` folder, as shown; elsewhere Python won't find it. Stop the
systemd service first if it's running: it uses port 8080.)

## Other ways to run it

- **Without the web page:** `ota_station.py` in `fmlink` is the same
  station in a terminal, with typed commands. Only needs steps 1, 2
  (`fmlink` alone), 4, 5 and 6:

  ```bash
  cd ~/Projects/fmlink
  ./ota_station.py --station-id <callsign>-1 --dst <callsign>-2 --phy audio --audio-port mic --radio --ack --auto
  ```

- **As a KISS TNC for Winlink (Pat):** see
  [RADIO_SETUP.md](https://github.com/md-thomas/fmlink/blob/main/RADIO_SETUP.md#winlink-peer-to-peer-pat-over-fmlink)
  for the AX.25 setup.
- **Desktop app (simulator only):**
  [fmlink_ui](https://github.com/md-thomas/fmlink_ui).

## Updating

```bash
cd ~/Projects
for r in fmlink ota_sim fmlink_web; do git -C $r pull; done
cd fmlink_web && ./install.sh      # or just: .venv/bin/pip install -e '.[test]'
```

Then restart the station (`systemctl --user restart fmlink-station`, or
Ctrl-C and `./run.sh`). Both stations should run the same version.

## Checking the install

The test suites take a couple of minutes (about 2.5 on a Pi 5):

```bash
cd ~/Projects/fmlink && python3 -m unittest discover -s tests -q
cd ~/Projects/fmlink_web && .venv/bin/python -m unittest discover -s tests -q
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `./run.sh`: `no venv at .../.venv` | Step 3 wasn't done in this folder. If you moved or renamed the folder, delete `.venv` and redo step 3: a venv doesn't survive a move. |
| `expected .../ota_sim to exist` | `ota_sim` isn't next to `fmlink_web` (step 2), or set `OTA_SIM_SRC`. |
| `No module named 'ota_sim'` when starting the simulator | Start it from inside `~/Projects/ota_sim` (step 10). |
| The page never updates live / websocket errors | An old uvicorn. Rerun `.venv/bin/pip install -e '.[test]'` in `fmlink_web`. |
| The station runs but never transmits | Step 4 for your interface, then log out and back in. `./interface_test.py ptt` shows whether it keys. |
| A TOADs radio stays keyed after the station was killed | A GPIO pin stays set if the program dies mid-transmit. `./interface_test.py release`, start the station again, or unplug the interface. |
| `./radio_stations.py` finds nothing | Replug the interface; check `lsusb` lists it. |
| Messages don't get through | Almost always levels: redo step 6, then see [RADIO_SETUP.md](https://github.com/md-thomas/fmlink/blob/main/RADIO_SETUP.md#troubleshooting). |
| Can't open the page from another computer | Use the computer's address, not `localhost`; check a firewall allows port 8080; don't use `--host 127.0.0.1`. |
| The service fails with an ALSA permission error, but `./run.sh` by hand works | This account gets its `/dev/snd` access from the logged-in desktop session rather than the `audio` group: `sudo usermod -aG audio $USER`, then log out and back in (or reboot). |
