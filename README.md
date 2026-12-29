# Satelitenempfang

Receives pictures from the Meteor-M weather satellites with a Raspberry Pi and an
RTL-SDR. `satrx.py` predicts the passes, records each one with
[SatDump](https://github.com/SatDump/SatDump) and lets it make the pictures.

## Setup

On 64-bit Raspberry Pi OS (Trixie):

```bash
sudo apt install git satdump rtl-sdr python3-ephem python3-pil
```

```bash
cd ~/Satelitenempfang && cp config.example.toml config.toml && nano config.toml
```

Enter the latitude and longitude of the antenna. `config.toml` is ignored by git, so the
location is never uploaded.

## Use

| Command | What it does |
|---|---|
| `python3 satrx.py passes` | lists the passes of the next 24 hours |
| `python3 satrx.py test` | records for 60 seconds, to check dongle and SatDump |
| `python3 satrx.py run` | waits for passes and records them, until stopped |

To run it in the background, also after a reboot:

```bash
sudo cp ~/Satelitenempfang/satrx@.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now satrx@$USER
```

Watch what it does:

```bash
journalctl -fu satrx@$USER
```

Restart it after changing `config.toml`:

```bash
sudo systemctl restart satrx@$USER
```

Only one program can use the dongle. Stop the service before using it by hand:
`sudo systemctl stop satrx@$USER`.

## Website

`satweb.py` shows the newest picture, the next passes and all earlier ones in the local
network, with north at the top. To start it, also after a reboot:

```bash
sudo cp ~/Satelitenempfang/satweb@.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now satweb@$USER
```

Then open `http://<name of the Pi>.local:8080`. The port can be changed in `config.toml`.
There is no password, so don't forward the port to the internet. The position of the station
isn't shown, but the pictures and pass times give away the region.

## Results

Every pass gets a folder in `~/meteor`, named after its start time in UTC. The pictures are
in `MSU-MR`; `satdump.log` shows what happened if there are none. Nothing is deleted
automatically: when the SD card has less than `min_free_mb` left, passes are skipped.

## Good to know

- Orbit data comes from CelesTrak, or from SatNOGS if that fails. It is refreshed once a
  day, and a failed download is repeated after 6 hours at the earliest, because CelesTrak
  blocks clients that keep retrying.
- When two passes overlap, the higher one is recorded.
- SatDump 1.2.2 sometimes hangs while starting. The script notices and restarts it.

## Tests

```bash
python3 -m unittest discover tests
```

`python3-sgp4` is needed for the check of the pass times, which is skipped without it.
