# CommandOS HQ Access origin

The origin uses the existing evidence renderer and reads the existing Nexus dashboard snapshot on each authorized request. Its listener is loopback-only and the configured Host must match exactly. It has no network or filesystem mutation endpoints. It checks the Cloudflare application JWT signature against the fixed team's public key set and requires the expected issuer, app audience, time bounds and owner email. It requires HTTPS on the client-facing side and emits private no-store responses. Keep source documents and credentials out of the curated evidence model.

## Local candidate

Run `python -B scripts/hq_access_origin.py --config <owner-local-config.json>` with the locally verified Python dependency `cryptography==50.0.0`. The configuration fields are `host`, `team`, `audience`, `owner_email`, `evidence`, `snapshot` and `port`. The evidence points to the existing curated HQ JSON. The snapshot points to the existing `state/dashboard-snapshot.json`. Use the exact approved team and Access app audience. Keep the configuration outside Git. The process makes outbound reads of the fixed team's public key endpoint and refuses redirects. Expired key-cache entries fail closed during an outage.

## Route acceptance

Apply the owner-only Access policy and private caching rule before enabling the proposed hostname. Configure the tunnel's Access validation with the expected team and audience. Route only to this loopback HTTP origin, preserve the configured Host and end ingress with a catch-all denial. Keep other services and ports outside the route. After deployment, verify authorized access on Windows and the owner's physical phone, denied access for a different identity, expired or revoked authentication, blocked direct origin access and private no-store behavior through the edge. Disable the pilot hostname and connector to roll it back.

Test the origin locally with `python -B -m unittest discover -s tests -p test_hq_access_origin.py -v`. The tests generate temporary signing keys and exercise origin authentication, key refresh, read-only requests, cache policy and metadata projection.

[Cloudflare JWT validation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/) · [Tunnel origin parameters](https://developers.cloudflare.com/tunnel/reference/origin-parameters/)
