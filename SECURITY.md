# Security

## Reporting a problem

Please do not open a public issue for a security problem. Write to the maintainers privately, through the contact
given where you obtained ClusterTriage, with the steps to reproduce it and the version (the image tag, or `info.version` in `/openapi.json`).
You will get an answer within five working days. Fixes are released as soon as they are ready, and the reporter is
credited unless they prefer not to be.

## Supported versions

Only the latest release receives security fixes.

## How ClusterTriage limits damage

- **Agents only read.** The tool servers they can reach have no write operations. Arguments that name what to read
  (job, node, namespace, pod, repository) are fixed to the incident, so text in a log cannot point an agent at other
  jobs or hosts.
- **Text from logs is data.** It is wrapped in tags that it cannot close, secrets and personal data are redacted before a
  model sees them, and a model's claims must cite evidence that the tools returned.
- **Nothing runs without approval.** Actions come from a fixed list, with parameters checked against the incident.
  The executor runs as its own process with its own token. It checks approvals, and requests to undo an action, in
  the database, not in the queue message, and checks the action policy again before running anything.
- **By default nothing is changed at all.** The actions server records approved actions; the web page says
  "Recorded, not run".
- **Keys have roles.** Ingest keys can create incidents but not read them. Keys are stored as SHA-256 digests. The
  web page uses a signed session cookie and refuses cross-site requests.
- **The audit log is append-only** in Postgres: a trigger refuses updates and deletes.

## Known limits

- `/docs`, `/openapi.json` and `/metrics` need no key. Do not expose them to the internet; restrict them at your
  ingress if needed.
- The API serves plain HTTP. Put it behind a TLS-terminating ingress or proxy, which should also send
  `Strict-Transport-Security`.
- API keys are shared secrets in `CLUSTERTRIAGE_API_KEYS`. Single sign-on is not supported yet.
