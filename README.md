# Docker Container Updater for Pi

Keeps the Docker Compose containers on a Raspberry Pi up to date, and puts the old version back if an update goes wrong.

Once a day, for each stack that has an update, it:

1. tests that the stack works now
2. downloads the new version
3. stops the stack and backs up its data
4. tests the backup by restoring it to a scratch folder
5. updates the stack and tests it again

If anything fails, the old version and its data go back.

It runs on the Pi itself and needs no other computer. It can send alerts through [Gotify](https://gotify.net), and to an iPhone through [iGotify](https://github.com/androidseb25/iGotify-Notification-Assistent).

**[Requirements and instructions](INSTRUCTIONS.md)**

It runs as root and stops, backs up and replaces your containers and their data. Keep your own backups too.

Licensed under the GNU General Public License, version 2. It comes with no warranty. See [LICENSE](LICENSE).
