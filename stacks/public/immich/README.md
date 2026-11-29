# Immich Stack

Immich is a vendor stack on the `public` host. `compose.yaml` is upstream's file; every local change lives in `compose.override.yaml`.

## Settings

`appdata/immich-config.json.j2` holds Immich's system settings, and `IMMICH_CONFIG_FILE` points the server at it. Immich then ignores the settings stored in its database, and the admin settings pages are read-only. Change a setting in the template and deploy:

```bash
./run.sh --limit public --stack immich
```

- The file lists only the settings that differ from Immich's defaults. A key it omits takes the default, not a value from the database.
- A setting Immich rejects stops the server from starting.
- OAuth uses the full `.well-known` discovery URL as `issuerUrl`. Authentik's global issuer is `https://auth.faviann.com/`, and Immich's OAuth library rejects a per-application issuer URL whose discovered issuer differs.
- Password login stays enabled as the recovery path. `/auth/login?autoLaunch=0` reaches it.
- Changing `machineLearning.clip.modelName` empties smart search until Administration → Jobs → Smart Search → All runs. Turning on the storage template moves only new uploads until Storage Template Migration runs.

## GPU

The server uses the GPU for NVENC transcoding and the machine-learning container uses it through CUDA.

## Public sharing

`immich-public-proxy` serves shared albums and links at `photos.faviannusercontent.com`, and `server.externalDomain` makes Immich's share links use that host. The proxy reaches Immich over the stack network and exposes no login or API. Its router sets an explicit priority, because artifact-server's `*.faviannusercontent.com` rule would otherwise outrank it. Never route an application with logins on `faviannusercontent.com`; artifacts there run untrusted JavaScript and can set cookies for the whole domain.
