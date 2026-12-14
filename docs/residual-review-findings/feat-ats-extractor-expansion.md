# Known Residuals — feat/ats-extractor-expansion

Code-review residuals for the no-auth ATS extractor expansion (SmartRecruiters /
BambooHR / Teamtailor). Source: Tier-2 `ce-code-review`, 2026-06-26.

The clearly-actionable findings were fixed in `fix(review): harden ATS
extractors against hostile feed input`. The two P3 hardenings below were then
built in directly (`fix(review): bound download memory via streaming + cap
detail-fetch latency`). One pre-existing, module-wide P2 remains as a deferred
follow-up.

## P2 — DNS-rebinding TOCTOU in the egress guard (pre-existing, module-wide) — RESOLVED

`is_safe_public_url` resolved the host and validated IPs, then the HTTP client
re-resolved independently at connect time — a DNS-rebinding TOCTOU window.

**Fixed** by a module-wide IP-pinning transport (`ats_router.GuardedTransport` /
`_GuardedBackend`): all ATS/discovery egress now goes through a client whose
network backend resolves once, validates every IP, and connects to a vetted IP
literal — no second resolution, so the rebinding window is closed by construction.
SNI/cert/Host are preserved (httpcore keeps the origin host as `server_hostname`);
`verify=True` throughout. The IP classifier was also hardened for IPv4-mapped
forms (`::ffff:…`). Plan: `docs/plans/2026-06-27-001-fix-egress-ssrf-ip-pinning-plan.md`.
Verified offline (resolve-validate-pin logic) and via a gated live test
(`backend/test_egress_live.py`) that proves real HTTPS works through the transport
and a private-resolving host is refused.

A follow-up review of the transport (security + adversarial) surfaced two more
items, both fixed in the same effort:
- **6to4 / NAT64 / Teredo IPv6 bypass:** `_ip_is_public` only normalized
  IPv4-mapped (`::ffff:`); addresses like `2002:a9fe:a9fe::` (6to4 of
  169.254.169.254) or `64:ff9b::a9fe:a9fe` (NAT64) embed a private/metadata IPv4
  but classify as global. Now `_embedded_ipv4` extracts and re-validates the
  embedded IPv4 for all four translation prefixes.
- **Generic crawl path:** `backend/career_crawler.py` (the `verify=False` KMU
  crawl) now also routes through `make_guarded_client(verify=False, …)`, so the
  IP-pinning closes the same TOCTOU there; `verify=False` affects only TLS
  verification, not the SSRF guard.

All egress paths in the ATS/discovery surface are now behind the pinned
transport. The transport asserts its wrapping took effect (fail-closed on a
breaking httpx/httpcore upgrade).

## P3 — Download-memory bound — RESOLVED

`_guarded_get` now streams the response and aborts once `MAX_BODY_BYTES` is
exceeded, so an oversized/hostile body is never fully buffered (not just guarded
at parse time). Covered by `test_response_size_cap` and
`test_oversized_detail_body_keeps_summary`.

## P3 — Detail-fetch tail latency — RESOLVED

Detail calls now pass a shorter `DETAIL_REQUEST_TIMEOUT` (4s), bounding the
worst-case sequential detail loop well below the prior `CAP × client-default`.
