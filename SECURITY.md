# Security Policy

## Supported Versions

Django Observe Kit is pre-1.0. Security fixes are applied to the latest
released minor version. We recommend always running the most recent release.

| Version | Supported          |
| ------- | ------------------ |
| 0.3.x   | :white_check_mark: |
| < 0.3   | :x:                |

## Django 4.2

**Django 4.2 LTS is end-of-life: its support ended on 2026-04-07, and 4.2.30,
released that day, is its last release. Observe Kit accepts it so that projects
that have not upgraded yet can install it. This does not make Django 4.2 safe.
Use Django 5.2 LTS or later.**

As checked against [OSV](https://osv.dev) and PyPI on 2026-11-29 (the list will
go out of date; run your own dependency audit):

- **Django 4.2.30:** OSV lists eight advisories that affect it. None has a fix in
  the 4.2 series; the fixes are in 5.2.x and later.

  | CVE | OSV severity | Issue |
  | --- | --- | --- |
  | CVE-2026-15307 | High | GeoDjango spatial lookups allow file writes and outbound requests |
  | CVE-2026-15830 | Moderate | GeoDjango denial of service with nested geometry collections |
  | CVE-2026-53877 | Moderate | GeoDjango `GDALRaster` heap over-read |
  | CVE-2026-53878 | Moderate | `DomainNameValidator` accepts newlines (header injection) |
  | CVE-2026-6873 | Low | Signed cookie salt namespace collision |
  | CVE-2026-8404 | Low | Cached private responses: `Cache-Control` case |
  | CVE-2026-48587 | Low | Cached private responses: whitespace in `Vary` |
  | CVE-2026-48588 | Low | Cached private responses with unrelated cookies |

  **This is not the complete exposure.** The Django project's
  [security archive](https://docs.djangoproject.com/en/dev/releases/security/)
  lists further issues published after 4.2 reached end of life, with patches only
  for newer series. OSV does not list them for 4.2.30, which does not show that
  4.2 is unaffected. We have not tested them against 4.2.
- **Django REST framework:** 3.18 requires Django 5.2 or later, so on Django 4.2
  the newest is 3.17.2. OSV lists three **high** severity advisories that affect
  it, all fixed only in 3.18.2:
  [GHSA-33wh-fxxf-88vv](https://osv.dev/vulnerability/GHSA-33wh-fxxf-88vv)
  (CVE-2026-114138, CPU denial of service through the `Accept` header),
  [GHSA-3547-9m27-7rxg](https://osv.dev/vulnerability/GHSA-3547-9m27-7rxg)
  (CVE-2026-114136, `JSONParser` applies a codec named by the client) and
  [GHSA-xw6w-gcfp-cf8m](https://osv.dev/vulnerability/GHSA-xw6w-gcfp-cf8m)
  (CVE-2026-114137, `TokenProxy.delete()` revokes nothing). Versions before
  3.17.2, including the 3.16 minimum Observe Kit accepts, have two more
  moderate ones (CVE-2026-73228 and CVE-2026-73229).
- **Wagtail:** the `wagtail` extra requires `wagtail>=7.4.3`, which requires
  Django 5.2 or later, so it cannot be installed on Django 4.2. Observe Kit does
  not support Wagtail on Django 4.2.

Upgrading Observe Kit does not fix any of these; only upgrading Django does.

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

Instead, report them privately through one of the following channels:

1. **GitHub Security Advisories** (preferred): open a report via the
   ["Report a vulnerability"](https://github.com/wiphoo/django-observe-kit/security/advisories/new)
   button on the repository's Security tab.
2. **Email**: <wiphoo.m@toffoli.co.th>

Please include:

- A description of the vulnerability and its impact.
- Steps to reproduce, or a proof-of-concept.
- Affected version(s) and configuration (relevant `OBSERVE_KIT` settings).

## Response Process

- We aim to acknowledge your report within **3 business days**.
- We will provide an assessment and, where applicable, a remediation timeline
  within **10 business days**.
- We follow a coordinated disclosure process: we will work with you on a fix
  and public advisory, and we will credit reporters who wish to be named.

## Scope

Because Django Observe Kit handles request context, tracing, logging, and PII
sanitization, reports involving the following are especially relevant:

- PII leaking through logs, traces, Sentry, or audit sinks.
- Trace-context injection / trace-id poisoning from untrusted edges.
- Metrics label-cardinality amplification (denial of service).
- Unauthenticated exposure of the `/metrics` endpoint.

See [`CHANGELOG.md`](CHANGELOG.md) for the security defaults, and the
[known limitations](docs/pii.md#known-limitations) for gaps that are already documented.
