# epic-free-games

Portable app stack. Runs [epicgames-freegames-node](https://github.com/claabs/epicgames-freegames-node)
at container start and every six hours.

- It does not complete a claim. When the account is missing a free game, it
  mentions the user on Discord with a prefilled Epic checkout link to confirm.
  An unclaimed game is announced again at every run.
- When the Epic session expires, it sends a login link on this stack's
  hostname instead. That link requires Authentik.
- The web server listens only while a run is in progress. A `502` between runs
  is normal, so the stack has no Homepage tile.
- `appdata/config` holds the Epic session.
