<h1 align="center">HybridOps Core</h1>

<p align="center">
  <strong>Kubernetes-native continuity for planned workload retirement.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue.svg"></a>
  <a href="https://github.com/hybridops-tech/hybridops-core/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/hybridops-tech/hybridops-core/actions/workflows/ci.yml/badge.svg"></a>
</p>

<a id="why-hybridops-core"></a>
<a id="from-declared-intent-to-a-reviewable-operation"></a>

## How it works

A `ContinuityContract` declares the workload, the state to retain and the
stages required before the source can be retired. The Kubernetes controller
validates the contract and reports its status.

Before dispatching retirement, a separate executor checks the retained artifacts
against their recorded checksums and rechecks authority over the source. If
either check fails, retirement is blocked.

Workload adapters provide the operations for capture, verification and recovery.
Add an adapter through the [process protocol](hyops/controller/README.md#process-adapters)
without changing the controller.

## Quick start

- **Kubernetes:** [Install the controller](https://docs.hybridops.tech/guides/getting-started/quickstart/#kubernetes)
  and verify its rollout, then [choose an adapter](https://docs.hybridops.tech/guides/reference/continuity-adapters/).
  See the [release bundle guide](pkg/continuity/README.md) for manifest installation.
- **Workstation:** [Install the HyOps CLI](https://docs.hybridops.tech/guides/getting-started/quickstart/#workstation)
  to run blueprints and modules on Linux, macOS or Windows.

<a id="reference-scenarios"></a>
<a id="validated-operations"></a>
<a id="run-records"></a>
<a id="requirements"></a>
<a id="research-and-external-review"></a>

## Documentation

[Docs](https://docs.hybridops.tech/) · [Controller architecture](https://docs.hybridops.tech/architecture/continuity-controller/) · [Validated operations](https://docs.hybridops.tech/reference-scenarios/) · [Adopters](ADOPTERS.md) · [Research](RESEARCH.md)

## Contribute

[Contributing](CONTRIBUTING.md) · [Write an adapter](CONTRIBUTING.md#write-an-adapter) · [Roadmap](ROADMAP.md) · [Governance](GOVERNANCE.md) · [Security](.github/SECURITY.md)

## License

HybridOps Core is licensed under [Apache-2.0](LICENSE). See the [trademark notice](TRADEMARKS.md).
