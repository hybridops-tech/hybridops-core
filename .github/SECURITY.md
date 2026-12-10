# Security Policy

## Supported versions

| Version | Supported |
|---------|-----------|
| Latest stable release | Yes |
| `main` and pre-releases | Development and evaluation; reports accepted |
| Older stable releases | No — upgrade to the latest stable release |

## Reporting a vulnerability

**Do not open a public issue for security reports.**

Use [GitHub private vulnerability reporting](https://github.com/hybridops-tech/hybridops-core/security/advisories/new), or email **[security@hybridops.tech](mailto:security@hybridops.tech)** if you cannot use GitHub. Include:

- A clear description of the vulnerability and its potential impact
- Reproduction steps or a minimal proof of concept
- The affected version, commit, or tag and the environment in which it was observed

We acknowledge all reports within **5 business days** and will coordinate a fix and disclosure timeline with you. Credit is given to reporters in release notes unless you request otherwise.

## Scope

This policy covers the `hyops` CLI, drivers, modules, and packs shipped in this
repository, together with the official `common`, `helper`, and `app`
subprojects. Configuration examples and documentation are out of scope for
vulnerability reports, but corrections are welcome through the normal issue
tracker.
