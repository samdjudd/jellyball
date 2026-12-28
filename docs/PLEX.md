# Jellyball with Plex

Jellyball answers as an HDHomeRun network tuner, so Plex can use it directly.
Plex requires a **Plex Pass** for Live TV and DVR.

## Set up Plex

1. In the Jellyball dashboard, enable at least one channel. Plex refuses a
   tuner with an empty lineup.
2. In Plex, open **Settings → Live TV & DVR → Set Up Plex DVR**.
3. Jellyball is not discovered automatically. Choose to enter the address
   manually and use `http://<jellyball-host>:8000`.
4. For the guide, choose **XMLTV** and use
   `http://<jellyball-host>:8000/plex/epg.xml`. Use this one, not `/epg.xml`:
   its channel ids are the tuner's channel numbers, which is how Plex matches
   the two.
5. Check the channel mapping and finish.

Use the server's LAN address, not `localhost`, unless Plex and Jellyball share
a network namespace.

After you add or remove teams, rescan channels on the DVR's settings page in
Plex and refresh the guide. Channel numbers start at 1000, are saved in the
database and are not reused, so existing channels keep their mapping.

## Run this version on Unraid

The published image contains Plex support only from the release that includes
it. To run a branch, build it on the server (`<owner>` and `<branch>` are the
GitHub account and branch). In the Unraid terminal:

```bash
mkdir -p /tmp/jellyball-src /mnt/user/appdata/jellyball && chown 1000:1000 /mnt/user/appdata/jellyball
```

```bash
curl -fL https://github.com/<owner>/jellyball/archive/refs/heads/<branch>.tar.gz | tar xz --strip-components=1 -C /tmp/jellyball-src
```

```bash
docker build -t jellyball:plex /tmp/jellyball-src/Jellyball
```

```bash
docker run -d --name jellyball --restart unless-stopped \
  -p 8000:8000 \
  -v /mnt/user/appdata/jellyball:/app/data \
  -e PUBLIC_BASE_URL=http://<unraid-ip>:8000 \
  --memory 2g --cpus 2 \
  --security-opt no-new-privileges:true --cap-drop ALL \
  jellyball:plex
```

The dashboard password is in
`/mnt/user/appdata/jellyball/dashboard-password.txt` (user `admin`).

If Plex has its own address on a custom network such as `br0`, turn on **Host
access to custom networks** in Unraid's Docker settings, or the two cannot reach
each other.

## Limits

* `PLEX_TUNER_COUNT` (default 4) is how many channels can play or record at
  once. Each is one ffmpeg remux; video is not transcoded by Jellyball.
* Plex saves the tuner count and address when you add the tuner. Remove and add
  the tuner after changing them.
* The tuner endpoints need no password, like the playlist. Keep the port on your
  LAN, or set `PLAYBACK_ALLOW_CIDRS`.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Plex does not accept the address | `http://<jellyball-host>:8000/discover.json` opens from another machine, and `BaseURL` in it is an address Plex can reach. If not, set `PUBLIC_BASE_URL`. |
| No channels found | `/lineup.json` lists channels. Off-season teams are hidden by default. |
| Channel will not play | Open its `URL` from `/lineup.json` in VLC. If VLC plays it, the problem is in Plex. Otherwise see `jellyball.log`: "Plex tune failed" carries ffmpeg's error. |
| "All tuners in use" | Raise `PLEX_TUNER_COUNT`. |
