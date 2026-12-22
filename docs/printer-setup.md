# Printer quick start

Start with a [sliced and approved job](../README.md#slice-and-inspect).
The Rust printer client, Rust gateway and Python printer commands do not
load printer settings from `.env`. **Export `PRINTER_*` and
`MATERIALIZE_GATEWAY_*` in the shells that run them.** Only the gateway
and direct Rust client need the printer access code.

## Build the binaries

In a Bash terminal in the tool checkout, with Rust installed, run

```bash
cargo build --locked -p materialize-printer-cli -p materialize-gateway
export PATH="$PWD/target/debug:$PATH"
```

For `cargo build --release`, use `target/release` instead. Choose **one**
of the following setups in this terminal. Start with a fresh shell so a
previous printer's ports and certificate settings cannot carry over.

## Fake printer

No hardware or printer secrets are needed. In a second terminal in the tool
checkout, start the simulator and leave it running.

```sh
./target/debug/materialize-printer fake --model p1 | \
  python3 -u -c 'import json, sys; print(json.loads(sys.stdin.readline())["shell"])'
```

The Python command prints the ready message's `shell` field as export
commands. Check that `PRINTER_HOST` is `127.0.0.1`. Paste all seven exports
into the first terminal, including the three generated ports. The fake
serves MQTT, FTPS and JPEG frames on those ports.
Skip to [Start the gateway](#start-the-gateway).

## Connect a Bambu P1S or P1P

1. On the printer, open **Settings > WLAN**, turn on **LAN Only Mode**, and confirm **Yes**.
2. Scroll down on the same page and turn on **Developer Mode**. Read the notice and select **Enable**. Current firmware can serve status and camera frames with Developer Mode off, but rejects print commands with HMS `0500-0500-0001-0007` (MQTT command verification failed). Bambu Handy can no longer control the printer in this setup. Bambu Studio still works over LAN.
3. Read the IP address and Access Code from **Settings > WLAN** and the serial from **Settings > Device**.
4. On macOS, open **System Settings > Privacy & Security > Local Network** and allow access for the app running the client.
5. Enter the settings in the first terminal. Keep the access code out of chat, shell history and command flags.

   ```bash
   read -r -p "Printer IP: " PRINTER_HOST
   read -r -p "Printer serial: " PRINTER_SERIAL
   read -rs -p "Access code: " PRINTER_ACCESS_CODE
   echo
   export PRINTER_HOST PRINTER_SERIAL PRINTER_ACCESS_CODE
   export PRINTER_MODEL=p1
   ```

`p1` selects the connection protocol. The shipped P1S slice preset is
`MATERIALIZE_PRINTER=p1s`. There is no bundled P1P preset. Use a slice
for the actual machine. For direct checks in this terminal, run
`materialize-printer status` and `materialize-printer frame --out printer-frame.jpg`.

## Start the gateway

For either setup, choose a private random gateway token distinct from
the printer access code. Enter it here and again in the project terminal.
Keep this process running. Confirm it starts successfully before continuing.

```bash
read -rs -p "Gateway token: " MATERIALIZE_GATEWAY_TOKEN
echo
export MATERIALIZE_GATEWAY_TOKEN
export MATERIALIZE_GATEWAY_BIND=127.0.0.1:8080
materialize-gateway
```

## Check status and print

In a Bash terminal in `my-part` with the tool environment activated, run

```bash
read -rs -p "Gateway token: " MATERIALIZE_GATEWAY_TOKEN
echo
export MATERIALIZE_GATEWAY_TOKEN
export MATERIALIZE_GATEWAY_URL=http://127.0.0.1:8080
python -m materialize status
python -m materialize frame --out jobs/printer-frame.jpg
```

Check the reported state and JPEG. On hardware, confirm the intended
machine is idle, the plate is clear and the loaded filament and plate match
the slice. The next command uploads **and starts** the approved job.
Choose a timeout in seconds longer than the estimated print time.

```sh
python -m materialize print jobs/clip --timeout 3600
```

The command watches for FINISH or FAILED and records status, frames and
an outcome under `jobs/clip/runs/` by default. A timeout does not stop the
machine. A fake run also changes the job state. Rebuild, slice and approve
again before another run.

## Raspberry Pi deployment

For an always-on gateway, [deploy/](../deploy/) contains a systemd unit
that reads `/etc/materialize/gateway.env` and a sample environment file.
After configuring the service, `deploy/deploy.sh` cross-compiles with
`cargo zigbuild` for aarch64 Linux, copies the binary to `PI_HOST` and
restarts the service over SSH. Protect remote access with an encrypted
tunnel or TLS reverse proxy. Keep the plaintext listener private.

## Turn off the heaters

Run `materialize-printer heaters-off` to set the nozzle and bed targets to zero.
The command requires a fresh status of FINISH, FAILED, IDLE, or PAUSE.
It prints `"ok": true` only after the printer reports both targets at zero
after the command was sent. Rejection or missing confirmation within five
seconds (adjustable with `--timeout-ms`) produces an error and a nonzero exit.
Zero targets do not prove that the nozzle or bed has physically cooled.

## Upload a print file

FTPS uploads can take longer than 20 seconds. The data connection times out
after 20 seconds without progress or if the average rate falls below 40 KB/s
after the first 20 seconds. The client reports progress on stderr every
10 seconds during transfer and waits up to 60 seconds for final confirmation.

## Photograph a finished P1S print

Run the dry run first. It needs no printer credentials or connection.

```sh
materialize-printer raise-bed --gcode-3mf job.gcode.3mf --clearance-mm 10 --park --dry-run
materialize-printer raise-bed --gcode-3mf job.gcode.3mf --clearance-mm 10 --park --frame-out finished.jpg
```

Live runs require `--gcode-3mf` of the sliced plate that was printed.
Use `--plate N` to select a specific plate. With no plate selected, the CLI
uses the tallest height across all plate G-code entries in the archive. For
each plate it uses the larger of the header height and the scanned height when
both are available. Measure the tallest material
on a failed or spaghetti print and pass `--part-height-mm` if it exceeds
the sliced height. The CLI uses the larger height. Use `--part-height-mm`
alone only with `--dry-run`. Never guess a height.

`--park` moves the toolhead to the back-right at X250 Y250 by default.
Use `--park-x` and `--park-y` to choose coordinates from 0 to 256 mm inclusive.
Parking requires both X and Y to be homed. Z moves to the clearance target
before the toolhead moves in XY.

The default nozzle clearance is 20 mm. The move must leave at least 10 mm
at or below the 248 mm Z limit. A fresh report must show FINISH, IDLE, or FAILED
and report Z as homed. The CLI never sends G28 because homing Z raises the
P1S bed into the nozzle and can crash into a part. Lift or remove the part
if homing is needed, and home from the printer screen with the bed clear.
With `--frame-out`, the CLI waits 30 seconds by default (`--settle-secs`), then discards one warm-up frame because the P1S camera serves a stale first frame on a fresh connection.
The CLI waits `--frame-warmup-secs` (default 3 seconds), then saves a fresh frame.
The JSON field `frame.warmup_frames` counts discarded frames (0 if the warm-up grab failed).
After publishing the move, the CLI watches for rejection for three seconds.
The watch does not confirm that the bed reached the target. In the JSON
output, `moved: true` means the move was sent, including when the printer
reports an error or the camera grab fails afterward.

## After starting a print

For any agent that starts a print. Estimate and timer checks use read-only status requests.

1. Right after `materialize-printer start`, get the finish estimate with
   `materialize-printer eta --gcode-3mf <plate.gcode.3mf>`.
   It polls read-only status for up to 3 minutes until the printer reports a
   nonzero remaining time or reaches FINISH or FAILED. If the live value stays
   at 0 while printing, it uses the sliced estimate from the gcode.3mf.
2. Read `check_at` from the JSON. Set a one-time timer or routine in your own
   agent platform for `check_at`. Never sleep or poll in a loop.
3. When the timer fires, run `materialize-printer status`.
   - Still RUNNING, PREPARE or SLICING: set a new one-time timer for the new
     `check_at`. If it is absent, rerun status with the same `--gcode-3mf`
     and plate selection to get a slice fallback.
   - FINISH: take the finish photo with
     `materialize-printer raise-bed --gcode-3mf <plate> --clearance-mm 10 --park --frame-out <jpg>`.
     Log the plate complete. Notify the human to clear the plate, and wait for
     them to say it is cleared before starting the next plate.
   - FAILED: take a photo with `materialize-printer frame --out <jpg>` and notify
     the human with the photo and the HMS list. Do not start the next plate.

`remaining_minutes` is the raw P1S `mc_remaining_time` in minutes.
`remaining_seconds` is `remaining_minutes` times 60 for printer reports.
With a slice fallback, the CLI reports the estimated seconds left for that slice.
Use `--plate N` to select the plate in a multi-plate archive. Without it, the
CLI uses the largest available estimate.
