<h1 align="center">HybridOps Core</h1>

<p align="center">
  <strong>Kubernetes-native continuity for planned workload retirement.</strong>
</p>

<p align="center">
  A <code>ContinuityContract</code> declares what must survive retirement. The executor verifies the retained data and checks authority over the source before an adapter can retire it.
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue.svg"></a>
  <a href="https://www.python.org/"><img alt="Python >= 3.11" src="https://img.shields.io/badge/python-%3E%3D3.11-blue"></a>
  <a href="https://github.com/hybridops-tech/hybridops-core/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/hybridops-tech/hybridops-core/actions/workflows/ci.yml/badge.svg"></a>
</p>

<p align="center">
  <a href="https://github.com/hybridops-tech/hybridops-core/blob/main/adapters/README.md">Workload adapters</a> ·
  <a href="https://github.com/hybridops-tech/hybridops-core/blob/main/CONTRIBUTING.md#write-an-adapter">Write an adapter</a> ·
  <a href="https://docs.hybridops.tech/">Documentation</a> ·
  <a href="https://hybridops.tech/papers">Research</a>
</p>

## Quick start

- **Kubernetes:** [Install the controller](https://github.com/hybridops-tech/hybridops-core/blob/main/pkg/continuity/README.md) from a [Core release](https://github.com/hybridops-tech/hybridops-core/releases) containing `hyops-continuity.tar.gz`, or [build the bundle from source](https://github.com/hybridops-tech/hybridops-core/blob/main/pkg/continuity/CONTRIBUTING.md).
- **Workstation:** [Install the CLI](https://docs.hybridops.tech/guides/getting-started/quickstart/) on Linux, macOS or Windows, then run `hyops quickstart`.

<a id="why-hybridops-core"></a>

## From declared intent to a reviewable operation

A `ContinuityContract` identifies the workload revision, the ordered stages
and the recovery sets they require. The controller validates the contract and
publishes status. Creating a contract does not dispatch work or grant deletion
authority.

A separate executor binds the request to its contract and adapters. Before
a destructive stage, it reads the required artifacts, compares their SHA-256
digests with the records from the producing stages, and rechecks authority.
Workload-specific checks and actions use the [adapter protocol](hyops/controller/README.md#process-adapters).

<a id="reference-scenarios"></a>

## Validated operations

Workstation blueprints apply environment policy, check dependencies and
record the outcome of each stage. Browse the [blueprint index](https://docs.hybridops.tech/platform/blueprints/)
or follow a complete operation:

- [Authoritative on-prem foundation](https://docs.hybridops.tech/reference-scenarios/authoritative-onprem-foundation/)
- [PostgreSQL HA recovery cycle](https://docs.hybridops.tech/reference-scenarios/postgresql-ha-dr-cycle/)
- [Kubernetes HA platform foundation](https://docs.hybridops.tech/reference-scenarios/gitops-kubernetes-foundation/)
- [Network lab continuity](https://docs.hybridops.tech/reference-scenarios/network-lab-continuity/)

<table align="center">
  <tr>
    <td align="center"><strong>87</strong><br><sub>runtime modules</sub></td>
    <td align="center"><strong>31</strong><br><sub>reference blueprints</sub></td>
    <td align="center"><strong>64</strong><br><sub>decision records</sub></td>
    <td align="center"><strong>8</strong><br><sub>supported targets</sub></td>
  </tr>
</table>

## Run records

On Kubernetes, [terminal status](hyops/controller/README.md#terminal-status)
identifies the retained run record. It records the adapters used, authority
decisions and stage outcomes. Workstation runs write records under the
environment's runtime root, in `logs/module/<module_id>/<run_id>/` or
`logs/init/<target>/<run_id>/`.

## Requirements

- Kubernetes bundle: Kubernetes 1.35 with a schedulable Linux amd64 node.
- Workstation CLI: Python 3.11 or later. Each module documents its execution dependencies.

## Research and external review

See [Research and External Review](https://github.com/hybridops-tech/hybridops-core/blob/main/RESEARCH.md) for papers, implementation references and technical reviews.

## Documentation

[Operator documentation](https://docs.hybridops.tech/) · [Project site](https://hybridops.tech/) · [Roadmap](https://github.com/hybridops-tech/hybridops-core/blob/main/ROADMAP.md)

Collection sources: [common](https://github.com/hybridops-tech/ansible-collection-common) · [helper](https://github.com/hybridops-tech/ansible-collection-helper) · [app](https://github.com/hybridops-tech/ansible-collection-app)

[Contributing](https://github.com/hybridops-tech/hybridops-core/blob/main/CONTRIBUTING.md) · [Governance](https://github.com/hybridops-tech/hybridops-core/blob/main/GOVERNANCE.md) · [Maintainers](https://github.com/hybridops-tech/hybridops-core/blob/main/MAINTAINERS.md) · [Code of Conduct](https://github.com/hybridops-tech/hybridops-core/blob/main/CODE_OF_CONDUCT.md) · [Security](https://github.com/hybridops-tech/hybridops-core/blob/main/.github/SECURITY.md)

## License

HybridOps Core is licensed under [Apache-2.0](LICENSE). See the [trademark notice](TRADEMARKS.md).
