# Requirements and instructions

A "stack" on this page is one Docker Compose project, usually one compose file. Its name is the project name, which you can see with `sudo docker compose ls`.

## Requirements

| You need | How to check |
|---|---|
| A Raspberry Pi with 64-bit Raspberry Pi OS, Bookworm (12) or newer | `dpkg --print-architecture` shows `arm64` |
| Python 3.11 or newer (included in Bookworm) | `python3 --version` |
| Docker with the Compose plugin | `docker compose version` |
| `zstd`, which compresses the backups | `zstd --version`; if missing, `sudo apt install zstd` |
| A user that can use `sudo` | `sudo -v` |
| Containers started from compose files on this Pi | `sudo docker compose ls` lists them |
| Free space of about three times a stack's data and new images, plus 2 GB | `df -h` |

Optional: a [Gotify](https://gotify.net) server for alerts. For alerts on an iPhone, you also need [iGotify](https://github.com/androidseb25/iGotify-Notification-Assistent), which passes Gotify's messages on to the iPhone app.

## Before you install

- Turn off any other automatic updater, such as Watchtower.
- Each stack is offline while its data is backed up and the backup is tested. For most stacks this takes a minute or two.
- An update installs whatever the image's publisher released. Put anything you would rather update yourself in `alert_only`.
- Backups stay on the same Pi. They undo a bad update, but do not protect you if the SD card or drive fails.

## Install

1. Download it to the Pi:

   ```bash
   git clone https://github.com/thebrokennomad/Docker-Container-Updater-For-Pi.git
   cd Docker-Container-Updater-For-Pi
   ```

2. Install it. This changes no containers and does not turn on the daily run.

   ```bash
   sudo ./install.sh
   ```

3. Choose your settings (see [Settings](#settings)). The defaults work for most Pis.

   ```bash
   sudo nano /etc/docker-updater/config.json
   ```

4. See what it would do. This changes nothing.

   ```bash
   sudo docker-updater check
   ```

5. Try it on one stack while you are there to watch:

   ```bash
   sudo docker-updater run --project NAME --force
   ```

   `--force` does the whole procedure, including the backup and its test, even if the stack is already current.

6. When you are happy with it, turn on the daily run:

   ```bash
   sudo systemctl enable --now docker-updater.timer
   ```

## Settings

They are in `/etc/docker-updater/config.json`. Changes apply to the next run.

| Setting | What it does | Default |
|---|---|---|
| `alert_only` | Stacks to tell you about, but never update. | none |
| `ignore` | Stacks to skip completely. Also takes the names of containers started without a compose file. | none |
| `update_last` | Stacks to update after all the others, such as a reverse proxy. | none |
| `addresses` | Web addresses to test for each stack, before and after its update. | none |
| `test_all_addresses_after` | Stacks after whose update every address is tested, such as a reverse proxy. | none |
| `gotify_url` | Your Gotify server. Leave empty for no alerts. | empty |
| `system_docker` | Whether to update the containers in the Pi's normal Docker. | `true` |
| `rootless_users` | Users whose rootless Docker containers to update as well. | none |
| `keep_backups` | How many tested backups to keep for each stack. | 3 |
| `max_data_gb` | Stacks with more data than this are left alone, because backing them up would keep them offline for long. | 10 |

An example:

```json
{
 "alert_only": ["example-app-1"],
 "ignore": ["example-app-2"],
 "update_last": ["example-proxy"],
 "addresses": {
  "example-app-3": ["https://app3.example.com/"],
  "example-app-4": ["https://app4.example.com/"]
 },
 "test_all_addresses_after": ["example-proxy"],
 "gotify_url": "http://192.168.1.10:8080",
 "system_docker": true,
 "rootless_users": [],
 "keep_backups": 3,
 "max_data_gb": 10
}
```

### Alerts

Without Gotify, everything is written to the log only. To get alerts through Gotify, and through iGotify if you connected it to your Gotify server:

1. In Gotify, create an application and copy its token.
2. Set `gotify_url` in the settings.
3. Save the token on the Pi. Paste it, press Enter, then press Ctrl+D.

   ```bash
   sudo install -m 600 /dev/stdin /etc/docker-updater/gotify.token
   ```

4. Send a test alert:

   ```bash
   sudo docker-updater test-alert
   ```

### Addresses with your own certificate authority

If an address in `addresses` uses a certificate from your own certificate authority, save the authority's public certificate as `/etc/docker-updater/ca.pem`.

### The time of the daily run

It runs at 5:00 in the Pi's time zone. To change that, run `sudo systemctl edit docker-updater.timer` and add these lines with your own time. The empty `OnCalendar=` removes the old time.

```ini
[Timer]
OnCalendar=
OnCalendar=*-*-* 03:30:00
```

## Commands

| Command | What it does |
|---|---|
| `sudo docker-updater check` | Lists available updates and stacks it would leave alone. Changes nothing. |
| `sudo docker-updater verify` | Tests all running stacks. Changes nothing. |
| `sudo docker-updater run` | Does what the daily run does, now. |
| `sudo docker-updater run --project NAME` | The same, for one stack. |
| `sudo docker-updater run --project NAME --retry` | Tries a version again that failed before. |
| `sudo docker-updater test-alert` | Sends a test alert. |
| `journalctl -u docker-updater -n 100` | Shows the last daily run. |
| `systemctl list-timers docker-updater.timer` | Shows when the next daily run is. |
| `sudo systemctl disable --now docker-updater.timer` | Turns the daily run off. |

## What it tests

A stack passes when its containers are running, are healthy if they have a health check, and do not keep restarting. Its published ports and the addresses in `addresses` must also answer the way they did before the update.

It does not log in to your apps or click through them, so an app can pass and still have a problem.

## What it does not update

It tells you about these, but leaves them alone:

- Images pinned to an exact version, such as `example-app:1.2.3`.
- Larger version changes. For example, `example-app:2` gets new builds of 2, but does not move to 3.
- Containers started without a compose file, and stacks whose compose file is not on the Pi, such as those made in the web page of a container manager.
- Stacks that were already failing before the update.
- Stacks whose compose file was edited but not applied. Run `docker compose up -d` yourself first.
- Stacks whose data is over `max_data_gb`.
- Stacks whose data could not be put back safely: data on a separate drive or network share, shared with another stack, in a system folder, or using a whole home folder.

Images built on the Pi are skipped. Images that need a login to download are not supported, so add those stacks to `ignore`.

A version that failed is not tried again until a newer one comes out, unless you use `--retry`.

## Backups

They are in `/var/backups/docker-updater/`, in one folder per stack and date. They hold your apps' private data, and only root can read them.

A failed update puts the data back by itself. To go back later, for example when you notice a problem the next day:

1. Find the backup from before the update. Each one is a folder named after the stack, date and time:

   ```bash
   sudo ls -R /var/backups/docker-updater
   ```

2. See what is in it. Under `data`, the list shows each archive and the folder or file it belongs to (`path`).

   ```bash
   sudo cat /var/backups/docker-updater/system-example-app/20261229-050012/manifest.json
   ```

3. In the stack's folder, stop it with `docker compose stop`.
4. For each archive, move the current folder aside, then unpack the archive into the folder above it. For `/home/pi/example-app/data`:

   ```bash
   sudo mv /home/pi/example-app/data /home/pi/example-app/data.old
   ```

   ```bash
   sudo tar --zstd --numeric-owner --acls --xattrs -xpf /var/backups/docker-updater/system-example-app/20261229-050012/data-0.tar.zst -C /home/pi/example-app
   ```

5. In the compose file, set the image to the old version's exact number, such as `example-app:1.2.3`. The number is in the update alert and in `journalctl -u docker-updater`. With an exact number, the next run does not update it again.
6. Start the stack with `docker compose up -d`. When it works, delete the `.old` folder.

If the old version has no number, use the copy that was kept from before the last update. Its name is `docker-updater-previous/STACK-SERVICE:latest`, as shown by `sudo docker images`. Add the stack to `ignore` for as long as you use that copy.

## If something goes wrong

- **An update failed:** the old version should be running again. The reason is in the alert and in `journalctl -u docker-updater`, and the app's own log is in `/var/lib/docker-updater/failure-logs/`.
- **The power went out during an update:** the old version goes back when the Pi starts.
- **An alert says the rollback also failed:** the stack needs you. The alert names the backup to use.

## Update or remove Docker Container Updater itself

To update it, in the folder you downloaded:

```bash
git pull
sudo ./install.sh
```

Your settings are kept. To remove it, run `sudo ./uninstall.sh`. Your containers, backups and settings stay.

## Files on the Pi

| Location | What is there |
|---|---|
| `/opt/docker-updater/` | The program |
| `/etc/docker-updater/` | Settings, alert token and optional certificate |
| `/var/backups/docker-updater/` | Backups |
| `/var/lib/docker-updater/` | Its own notes, and logs of failed updates |

## For developers

Run the tests on a Pi, in the folder you downloaded. They use only a temporary folder.

```bash
sudo python3 -B -m unittest test_docker_updater -v
```
