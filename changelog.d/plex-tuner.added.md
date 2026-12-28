Plex support without a bridge: Jellyball answers as an HDHomeRun tuner
(`/discover.json`, `/lineup.json`, `/auto/v<number>`) with a matching guide at
`/plex/epg.xml`. Channel numbers are saved, so Plex's mapping survives restarts
and catalog changes. `PLEX_TUNER_COUNT` (default 4) limits simultaneous
streams. See `docs/PLEX.md`.
