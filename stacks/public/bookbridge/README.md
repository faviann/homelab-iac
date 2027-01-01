# BookBridge Stack

BookBridge keeps one position per book across Audiobookshelf (listening) and Calibre-Web Automated (reading on a Kobo). It is a host-bound app stack on the `public` Docker host.

```text
phone <-> Audiobookshelf <-> BookBridge <-> Calibre-Web Automated <-> Kobo
```

## Access

- LAN and VPN only: `https://bookbridge.local.faviann.com`, with `local-ip-restriction@file`. The phone and the Kobo never contact it.
- It has its own accounts. The first visitor creates the admin account, so do that right after the first deploy.

## Settings

- The server addresses in `compose.yaml` seed the first boot only. Change them in the web UI afterwards.
- Each reader enters their own credentials under Account, My Integrations: an Audiobookshelf API key, and the Calibre-Web Automated login with its Kobo sync token. They are stored encrypted in `appdata/data`, with the key in `secret.key` beside them. Neither belongs in this repo.

## Limits

- The Kobo sends and receives positions only when it syncs over Wi-Fi, and only for books downloaded from Calibre-Web Automated.
- The built-in aligner reads English only. Other languages fall back to Whisper, which is slower.

## Deploy

```bash
./run.sh --limit public --stack bookbridge
```
