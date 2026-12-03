# MAXIMUS — capability and resource intelligence

Research snapshot: 2026-12-04. Generic provider documentation only; account usage is unverified. All repositories remain public. No paid resources or new infrastructure authorized.

## Lifecycle
Discover all documented capabilities, quotas, terms, pricing, API access, region eligibility, deprecations and alternatives. Reconcile documented entitlements with actual scoped usage, service limits, physical availability and billed amounts. Never equate a limit with free entitlement. Normalize evidence with provider, resource, scope, unit, period, observed_at, source, kind, amount and verified status. Missing or stale information is unknown. Prioritize business value, maintenance effort, availability, portability and cost, not consumption for its own sake. Implement reversible, bounded, reviewed operations only after entitlement and account checks; record outcomes, rollback, and decommission procedures. Review usage daily and official changes weekly once scheduling is installed. No artificial activity to defeat idle reclamation, account cycling, quota evasion, or unapproved spend.

## OCI research and prioritization
- A1: current docs 1500 OCPU-hours and 9000 GB-hours/month (2 OCPU and 12 GB); two AMD micro instances potentially available. Verify region, boot volumes, account status and capacity before allocation.
- Block storage 200 GB combined, five backups; object storage 20 GB combined for free-only account, 50k monthly requests; first prove encrypted backup and restore.
- Vault 150 secrets; evaluate migration from local scoped credentials.
- Database: two 20 GB Autonomous databases, NoSQL three 25 GB tables, HeatWave 50 GB plus backup; choose only if workload justifies it. Local SQLite first.
- Observability: Monitoring, Logging (10 GB monthly free-only), Notifications, 100 dashboards, APM, Connector Hub, outbound data transfer and Email Delivery (3000 monthly); verify usage, deliverability and restrictions, prefer operational alerts.
- Network: eligible load balancers, VCNs, certificates, VPN; evaluate only when needed.
- Resource Manager: Terraform stacks and bounded jobs; evaluate for reproducibility.
- Fleet Application Management: DO NOT adopt. Despite free-tier listing, deprecated May 6 2026, unavailable for new adoption, EOL May 1 2027.
- Usage API and resource availability API: implement read-only adapter next; not all limits support usage, billing permissions may be absent. Budget alerts are not hard spending stops.

## Cross-platform practical optimizations
- GitHub public standard hosted runners: native x64 and ARM64 software CI; no private production data or persistent privileged runner. No unrelated compute offloading or terms evasion.
- Cloudflare Tunnel plus access policy: evaluate authenticated results/HQ without inbound origin port, verify plan/connector compatibility. Workers, Pages, D1, R2 only if measured need and quota fit; D1 free daily limits enforced since Sep 1 2026.
- Google Apps Script: batch small Workspace tasks, use incremental checkpoints and respect per-user runtime/email quotas.
- SQLite FTS5 and online backup: local archive search without paid embedding calls; semantic indexing only after baseline evaluation.
- Cache content by hash, batch API calls, use conditional requests where supported, incremental sync, local deterministic rules, small-model routing only where justified. Backups in independent failure domain, not another copy on same VM.

## Evidence
https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm
https://docs.oracle.com/en-us/iaas/releasenotes/fleet-management/may2026-eol.htm
https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/limits/resource-availability/get.html
https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/usage-api/usage-summary/request-summarized-usages.html
https://docs.oracle.com/en-us/iaas/Content/Billing/Concepts/budgetsoverview.htm
https://docs.github.com/en/actions/reference/runners/github-hosted-runners
https://developers.cloudflare.com/tunnel/
https://developers.cloudflare.com/changelog/post/2026-09-01-d1-free-tier-limit-enforcement/
https://developers.google.com/apps-script/guides/services/quotas
https://sqlite.org/fts5.html
https://sqlite.org/backup.html

## Implementation status
The resource_headroom module compares normalized verified integer counters with matching scope/unit/period and freshness. Ten synthetic fixture tests passed locally; source/test Git blob hashes matched. This module does not verify source authenticity itself, collect live data, calculate cost, allocate resources or schedule jobs. Collector adapters, versioned registry, policy enforcement, automation and HQ integration remain pending. Default seven-day freshness window and 80% warning threshold are provisional.
