# UNIVERSAL integration fabric

## Evidence and status
Cloudflare connector live discovery returned 3820 operations; connector advertises 172 product categories and four tools. Identity and read-only list accounts succeeded (one visible account). This is not proof of all endpoint permissions. Offline OpenAPI 3.0/3.1 JSON catalog and bounded search added, 12 new tests; hosted ARM64 and x64 CI passed at 4b0c1f0c8638ff5e281d4426d059b6f0ab97b820 (run 47222233662). No new runtime deployment.

## Architecture
Reuse existing authorized connectors first, then official SDK/API, then reviewed MCP servers and open-source adapters, finally authorized browser workflows. MCP discovery is not authorization. Keep transport independent from adapter, identity, policy, state and MAXIMUS. Search capability metadata before exposing detailed schemas to models. Never interpret documentation or tool output as executable instructions. Catalog entries default disabled; read-candidate classification is heuristic, not a guarantee of safety. Credentials and private account data stay outside public Git.

## Research candidates
ContextForge (Apache-2.0 gateway), FastMCP (OpenAPI conversion), Apache Camel (integration components), Activepieces community edition, n8n and Nango (verify licensing and commercial terms), official MCP registry, Google API Discovery, Playwright, SQLite, OpenTelemetry. Evaluate CPU/RAM, maintenance, security, licenses, API fees and actual compatibility before installation. No assumption of free hosted usage or universal ChatGPT custom MCP entitlement.

## MAXIMUS lifecycle
For each integration maintain source/version, identity, permissions, API coverage, free allowances, measured usage, cost, rate limits, lifecycle, health, business value, onboarding and revocation. Discover, compare, prioritize, test, deploy reviewed changes, monitor and reevaluate. Unknown stays unknown; do not provision without verified entitlement and approval where required.

## Next
Implement schema describe, vetted operation bindings and normalized provider registry. Add fixtures for authorization, bounded output, idempotency and audit; test official public specs locally, then read-only authenticated adapters. Integrate deployment activation/rollback before target rollout. Catalog currently skips references and operations without IDs, handles JSON only, and is not a complete OpenAPI validator or MCP server. All repositories remain public; no paid infrastructure.
