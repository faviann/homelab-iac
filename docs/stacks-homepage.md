# Homepage Labels

Read when adding or changing Homepage visibility for a service.

Homepage runs one protected instance on `portal`, named `admin`. Services are autodiscovered from `cap_docker` hosts through the Docker socket proxies.

| Visibility | Label pattern |
| --- | --- |
| Any instance | `homepage.*` |
| Admin only | `homepage.instance.admin.*` |

Recommended baseline labels:

| Label | Purpose |
| --- | --- |
| `homepage.group` | section |
| `homepage.name` | display name |
| `homepage.href` | canonical URL |
| `homepage.description` | short description |
| `homepage.icon` | icon |

Example:

```yaml
labels:
  homepage.group: Media
  homepage.name: ${COMPOSE_PROJECT_NAME}
  homepage.href: https://${HOMEPAGE_FQDN}
```

For admin-only visibility, switch the prefix to `homepage.instance.admin.`. Existing stacks use the admin prefix.

Keep widget labels opt-in; they often need extra secrets or internal-only URLs.
