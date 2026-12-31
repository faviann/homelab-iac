# RomM Stack

RomM is a host-bound public app stack on the `public` Docker host. It stays edge-open at Traefik and uses native OIDC through Authentik.

## OIDC Ownership

Stack-owned:

- `compose.yaml`
- `appdata/config/config.yml`
- `.env.j2`
- this `README.md`
- RomM runtime OIDC environment variables rendered from `.env.j2`

Auth-owned:

- OIDC app manifest: `stacks/auth/auth/appdata/authentik/oidc-apps.yaml`
- OIDC blueprint template: `stacks/auth/auth/appdata/authentik/blueprints/80-oidc-apps.yaml.j2`
- Authentik signing key selection through `auth_romm_oidc_signing_certificate_name` in `inventory/host_vars/auth.yml`

Host-owned:

- `default_domain`
- `/data/roms/library` library mount
- `public_romm_*` vault-backed variable bindings in `inventory/host_vars/public.yml`

## OIDC Notes

- Authentik 2025.10+ defaults `email_verified` to `false`, so RomM needs a scope mapping that returns `email_verified: True`.
- `OIDC_SERVER_APPLICATION_URL` should use the Authentik application URL with its trailing slash intact.
- A user's email in RomM must match the user's email in Authentik.
- RomM links a first OIDC sign-in by email only to an account without a password. A password account that never signed in through Authentik gets a 403.
- First-time OIDC users are created in RomM in the default permission group, `Viewer`.
- If the provider stays on Authentik's symmetric default signing mode, metadata may advertise `HS256` and the JWKS endpoint may return `{}`, which breaks RomM OIDC login.
- The certificate/keypair referenced by `auth_romm_oidc_signing_certificate_name` must exist in Authentik.
- `OIDC_AUTOLOGIN=true` sends visitors straight to Authentik. `/login?bypass_autologin=true` reaches the local form, and local login stays enabled for recovery.

## Library Layout

RomM sees only `/data/roms/library`. The other folders feed it:

| Path | Holds |
|------|-------|
| `/data/roms/source/<platform>/` | Original ROMs, every version. Never modified. |
| `/data/roms/patches/<platform>/{hacks,translations}/` | Patch files, named after the game they produce, with `[Hack]` or `[T-En]` in the name so RomM tags it. |
| `/data/roms/library/bios/<platform>/` | Firmware. |
| `/data/roms/library/roms/<platform>/{1g1r,hacks,translations}/` | Playable ROMs that [Igir](https://igir.io) builds from the first two. |

- A game placed directly in `roms/<platform>/` is not scanned. It needs one of the category folders.
- RomM rejects web uploads under this layout, including saves from its patcher. Add files on disk and rescan.
- RomM recognizes a moved or renamed game by its content and keeps its entry.

## Deploy

```bash
./run.sh --limit public --stack romm
```
