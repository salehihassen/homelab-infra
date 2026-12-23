# quotes

Quotes web app (`QUOTE_DOMAIN`; `QUOTES_DOMAIN` redirects to it). Image built
from its own repository and published to GHCR (`QUOTES_IMAGE`).

- **Requires:** postgres (database `ductape`, settings in
  `/opt/postgresql/quotes.env`).
- **Backup:** `pg_dump` of `ductape` plus the env file.

The private-home cluster also runs it (`kubernetes/apps/quotes`,
[docs](../../../docs/kubernetes/private-home-apps.md)), with its data moved to
the cluster's own PostgreSQL. This copy stays until DNS has moved; once it is
stopped for the move, `ductape` here is only the pre-move copy.
