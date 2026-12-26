# navidrome

Music server for the home FLAC library: a web player plus the Subsonic API, so phones, PCs and
small players on the LAN can all stream the same collection.

| | |
|---|---|
| Image | `deluan/navidrome` (stock, pinned) |
| Web UI / API | `http://<pi5new>:4533` |
| Library | `/mnt/music` on the host, mounted read-only at `/music` |
| State | `./data` (SQLite database, caches) — git-ignored |
| Logs | `./logs/debug_YYYY-MM-DD.log` via `entrypoint.sh` |

## The library disk

`/mnt/music` is a separate ext4 data partition. Its `/etc/fstab` line carries
`nofail,x-systemd.device-timeout=10s`: when the disk is missing or broken the Pi still boots, and
the container simply sees an empty folder. A data disk without `nofail` can stop the boot.

The music itself is a one-way copy of the master library on the desktop PC, where ripping and
tagging happen. Navidrome only reads it.

## Clients

- Browser: the built-in web player.
- Android: any Subsonic client (e.g. Symfonium, Tempo). Symfonium can also send playback to a
  UPnP renderer on the LAN.
- Desktop: the browser, or a Subsonic desktop client such as Feishin.

## Operation

```sh
docker compose up -d          # first start, or after a compose/volume change
docker compose restart        # after an entrypoint change
```

The first user created in the web UI becomes the administrator. Navidrome watches the folder and
also rescans every hour (`ND_SCANSCHEDULE`), so a sync from the PC shows up without a restart.
