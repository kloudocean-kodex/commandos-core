# Provider capability and value management

This standard applies to every authorized cloud, API, SaaS, database, model provider and execution worker.

## Lifecycle
1. Discover official documentation, APIs, SDKs, quotas, region and account eligibility, pricing, licenses, terms and supported authentication.
2. Inventory actual account resources and limits using read-only calls; distinguish trial credits, recurring free allowances, paid quotas and unverified claims.
3. Record capabilities, evidence URLs, verification dates, permissions, usage, remaining headroom, business use cases and limitations in a private integration registry.
4. Prioritize useful capabilities by measurable benefit, reliability, maintenance burden and marginal cost. Unused capacity is not a reason to provision resources.
5. Test approved operations with minimal privileges, bounded resources and timeouts; record evidence, failures and rollback procedures.
6. Enable recurring deterministic checks for quota usage, service health, credential expiry, billing, backup integrity and relevant provider changes. Use model inference only for non-deterministic analysis or improvement.
7. Implement approved no-additional-cost, reversible changes; escalate new expenditure, destructive changes and permission expansion for owner approval.
8. Offboard by stopping dependent jobs, revoking provider credentials, preserving authorized records and verifying removal.

## Constraints
- Use only legitimate entitlements and authorized accounts; no quota evasion, artificial activity to prevent reclamation, or unsupported claims of perpetual free access.
- Keep credentials, private inventories, conversation data and operational reports outside public source repositories.
- Never treat public issues or comments as executable authorization.
- Prefer native APIs, short-lived identities, reproducible configuration, independently recoverable backups and portable interfaces.
- Every integration must distinguish planned, configured, tested and operational status.
- A failed or incomplete verification remains open; never claim success without evidence.

## Initial OCI implementation
Use the official OCI CLI/SDK and scoped instance principals where supported. Read service limits, resource availability and usage, and compare against current Free Tier documentation. Evaluate compute, storage, backups, networking, monitoring, database, secrets and automation services before allocating resources. No paid upgrade or additional expenditure without approval.

## Status
Design standard only. No provider credentials, live jobs, or provisioning are included in this file.
