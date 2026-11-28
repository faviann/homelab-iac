# Storyteller Stack

Storyteller is a host-bound public app stack on the `public` Docker host. It exposes an audiobook and ebook platform via published port, routed through Traefik.

## Ownership

Stack-owned:

- `compose.yaml`
- `.env.j2`
- this `README.md`

Host-owned:

- `default_domain`
- `public_storyteller_secret_key` vault-backed variable binding in `inventory/host_vars/public.yml`

## OIDC

- Authentik owns the client, defined in `stacks/auth/auth/appdata/authentik/oidc-apps.yaml`. The Storyteller provider config is `appdata/config/storyteller.json`, and the client secret reaches it as the Compose secret `/run/secrets/oidc_client_secret`.
- The provider name `Authentik` is tied to the callback path `/api/v2/auth/callback/authentik`. Renaming it breaks login.
- Auth.js does not auto-link by email. Existing local accounts must use Account page, "Link to Authentik" before signing in with SSO.
- New users in the `reading` group are auto-created with basic permissions.
- Password login stays enabled as the recovery path. Storyteller has no auto-redirect, so users still click the Authentik button.
- OPDS clients keep using passwords.

## Deploy

```bash
./run.sh --limit public --stack storyteller
```
