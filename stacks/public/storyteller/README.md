# Storyteller Stack

Storyteller is a host-bound public app stack on the `public` Docker host. It exposes an audiobook and ebook platform via published port, routed through Traefik.

## Ownership

Stack-owned:

- `compose.yaml`
- `.env.j2`
- this `README.md`

Host-owned:

- `default_domain`
- `/data/media/books` and `/data/media/audiobooks` library mounts
- `public_storyteller_secret_key` vault-backed variable binding in `inventory/host_vars/public.yml`

## OIDC

- Authentik owns the client, defined in `stacks/auth/auth/appdata/authentik/oidc-apps.yaml`. The Storyteller provider config, client secret included, renders from `appdata/config/storyteller.json.j2`.
- The provider name `Authentik` is tied to the callback path `/api/v2/auth/callback/authentik`. Renaming it breaks login.
- Auth.js does not auto-link by email. Existing local accounts must use Account page, "Link to Authentik" before signing in with SSO.
- New users in the `reading` group are auto-created with basic permissions.
- Password login stays enabled as the recovery path. Storyteller has no auto-redirect, so users still click the Authentik button.
- OPDS clients keep using passwords.

## Library

- Calibre-Web Automated owns `/data/media/books`, so both libraries are mounted read-only under `/library`. Import from there in **Copy** mode. Storyteller then converts EPUB 2 files, which are most of the library, in its own copy under `appdata/data`.
- The default "reference" mode cannot convert EPUB 2 files here, because it writes next to the original.
- Ebooks and audiobooks live in separate trees, so Storyteller never pairs them by itself. Select both and use "Merge books" before aligning.
- Do not add either library as a watch folder. That would import every book.

## GPU

Alignment runs on the host's Pascal card through CUDA. Keep the `cuda-12.9.0` image variant (named `cuda-12` after `3.0.0-beta.72`): the CUDA 13 variant ships a cuDNN without Pascal support.

`appdata/config/storyteller.json.j2` sets `ctcDevice` to `cuda`. The 2.x to 3.0 database migration stores `webgpu`, which leaves the NVIDIA card idle and runs on the CPU.

Restarting the container during an alignment leaves its job marked as running, and it never resumes. Cancel it in the UI and start it again.

## Deploy

```bash
./run.sh --limit public --stack storyteller
```
