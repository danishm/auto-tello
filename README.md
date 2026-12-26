# AutoTello

Control center and autonomy foundation for a standard DJI Tello, on Windows 11.
Built in stages. So far: the Wi-Fi link, the simulator, the control center, the Xbox controller and
the obstacle guard (stages 0 to 4). Next: autonomous skills.

## Setup (once)

    powershell -ExecutionPolicy Bypass -File scripts\setup.ps1

Creates `.venv`, installs dependencies, asks permission to add one firewall rule
(UDP 8890 and 11111, from the drone's address only), and downloads the depth model (94 MB).

## Fly

    .venv\Scripts\python -m autotello          # real drone
    .venv\Scripts\python -m autotello --sim    # simulated drone, home Wi-Fi untouched

The control center opens in your browser at http://127.0.0.1:8000. Press Connect, then Take off.
W A S D moves, the arrow keys climb, sink and turn, Shift is faster, L lands. Letting go of the
keys stops the drone. P saves a photo. "Cut motors" needs two presses and makes the drone drop: emergencies only.

### With an Xbox controller

Pair it with Windows over Bluetooth; AutoTello finds it, also if you switch it on later.

| Control | Action |
|---|---|
| Left stick | climb, sink, turn |
| Right stick | move |
| Hold A for 1 second | take off |
| B | land |
| RT | faster |
| View | save a photo to `photos/` |
| Y | obstacle guard on or off |
| LB + RB + X | cut the motors: the drone drops |

If the controller disconnects in flight, the drone hovers, and lands after 10 seconds unless you
take over. To change buttons, add for example this at the end of `autotello.toml`:

    [buttons]
    land = "menu"

### Obstacle guard

On by default; G on the keyboard or Y on the controller switches it. It works out from the camera
picture how many metres of free space lie straight ahead, slows forward flight from about 2 m, and
stops it at 1 m (`guard_stop_m`). When it can't tell, it also stops forward flight. That happens
when little floor is in view: close to a wall, which is why it often stops earlier than 1 m, when
flying high, or in the dark. "Show near things" tints what it considers near: amber under 2 m, red
under 1 m.

**It is an aid, not a guarantee.** It only looks forward: nothing protects the drone sideways,
backwards, upwards or downwards. It can miss glass, mirrors, wires and thin branches.

### Safety

It lands by itself when the battery reaches 10%, when no page has been open for 10 seconds, and
when you quit with Ctrl+C. Take-off is blocked below 20%.

Each flight is saved in `flights/<date-time>/`: `log.jsonl` (every action, plus telemetry) and
`video.h264` (raw video; VLC plays it).

To measure the video delay, open http://127.0.0.1:8000/?clock, point the drone's camera at the
screen and take a screenshot. The delay is the difference between the two clocks in it.

## Test the connection

Switch the Tello on, let its light cycle through the colours, then start straight away: left
waiting without a connection, it gets hot and switches itself off. The light may turn solid red
while it waits, which should clear once connected. If it stays red while connected, don't fly:
the manual lists that as a critical error. The motors never start in these tests.

    .venv\Scripts\python scripts\probe_wifi.py    # one connection, checks everything
    .venv\Scripts\python -m autotello link-test   # five connect/disconnect rounds

With one Wi-Fi adapter, both move it to the Tello and back, so **there is no internet
meanwhile**. A USB Wi-Fi dongle with a Windows ARM64 driver avoids that; it is used
automatically once plugged in.

Reports are saved in `reports/`.

## If it won't take off

The maker's phone app is no longer available, so these replace the parts of it that matter.
Switch the drone off and on first; it accepts only one kind of connection per power-up.

    .venv\Scripts\python -m autotello doctor      # reads the drone's fault flags, changes nothing
    .venv\Scripts\python -m autotello calibrate   # recalibrates its motion sensor; propellers off

## Without a drone

    .venv\Scripts\python -m autotello link-test --sim --rounds 1
    .venv\Scripts\python -m pytest

## Settings

Optional `autotello.toml` in this folder; every setting is listed in `src/autotello/config.py`.

    ssid = "TELLO-ABC123"     # only needed if several Tellos are in range
    wifi_password = ""        # only if you set one in the Tello app
    link_mode = "auto"        # auto | dedicated | switch
    speed = 35                # percent of full stick; boost_speed (70) while Shift is held

## If the program dies

A detached helper (`autotello.guardian`) notices, tells the drone to stop and land, then
reconnects your home Wi-Fi. If the laptop itself loses power, the drone lands on its own after
about 15 seconds without commands, and home Wi-Fi is restored the next time AutoTello connects.

## Development

    .venv\Scripts\python -m pytest              # everything runs against the simulated drone
    .venv\Scripts\python -m autotello --sim

The tests that run the real depth model are skipped until `scripts\setup.ps1` has downloaded it.

| Folder in `src/autotello/` | What it does |
|---|---|
| `net/` | joins the drone's Wi-Fi and restores yours |
| `drone/` | commands, telemetry and video; `binary.py` is the phone app's protocol, for `doctor` |
| `control/` | the 20 Hz flight loop with its safety rules, and the controller |
| `perception/` | distance ahead from the camera picture, and the obstacle guard |
| `web/` | the control center page |
| `sim/` | the simulated drone |
| `guardian.py` | lands the drone and restores Wi-Fi if the program dies |

Flights, photos and reports are not committed, because they show the inside of your home.

## Credits

The binary protocol follows [TelloPy](https://github.com/hanyazou/TelloPy) (Apache-2.0) and
[SMerrony/tello](https://github.com/SMerrony/tello) (MIT). The depth model is
[Depth Anything V2 Small](https://huggingface.co/onnx-community/depth-anything-v2-small)
(Apache-2.0); it is downloaded, not included.
