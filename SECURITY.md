# Security policy

## Reporting a vulnerability

Please do not open a public issue for security problems. Use GitHub's private
vulnerability reporting / Security Advisories for this repository (Settings →
Security) so maintainers can investigate and prepare a fix before disclosure.

Include:

- affected commit or version,
- a clear description of the issue and impact,
- reproduction steps or a minimal proof of concept,
- any suggested mitigation.

Do not include real Misskey tokens, booru API keys, instance URLs, or private
state data in reports. Redact logs before sharing.

## Automated checks

CI runs a settings-credential guard plus a gitleaks repository scan. These
checks reduce accidental leaks but do not replace private vulnerability
reporting.

## Supported versions

Security fixes are applied to the `main` branch. There are no maintained
release branches at this time.

## Scope

Examples of in-scope issues:

- credential or token leakage in logs, errors, heartbeat files, or images,
- bypass of the configured sensitive/content-warning/visibility behavior,
- unsafe handling of downloaded media or untrusted API responses,
- container or configuration issues that expose secrets.

The bot posts public or semi-public content from third-party booru sites. This
policy does not cover the content of posts selected by configured search tags,
nor vulnerabilities in Misskey instances or booru services themselves.
