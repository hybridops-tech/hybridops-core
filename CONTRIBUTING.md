# Contributing to HybridOps Core

Start with the [open issues](https://github.com/hybridops-tech/hybridops-core/issues)
or [good first issues](https://github.com/hybridops-tech/hybridops-core/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22).
Focused fixes can go straight to a pull request. Agree the design in an issue
before marking a new provider, architecture, module family or material
behaviour change ready for review.

Follow the [Code of Conduct](CODE_OF_CONDUCT.md) and
[project governance](GOVERNANCE.md). Report vulnerabilities privately as
described in the [security policy](.github/SECURITY.md).

## Pull request requirements

- Keep the change focused. Use the [PR template](.github/PULL_REQUEST_TEMPLATE.md)
  and add `Closes #<number>` or `Fixes #<number>` when there is an issue.
- Use `type(optional-scope): concrete outcome` within 72 characters. Use the
  contributor's name and email for commit authorship.
- Add tests for behaviour changes and update affected documentation or examples.
  Run the relevant [CI checks](.github/workflows/quality.yml) and record what
  passed or could not run.
- For module changes, follow the module README and include the specification,
  an example and any required readiness checks. Keep shipped blueprints
  independent of environment-specific configuration.
- Keep credentials, private data, generated state and unredacted run records
  out of the PR.

Use a draft for early review. Maintainers normally squash-merge after review
and required checks pass. Close linked issues when their acceptance criteria are met.

## Candidate validation

For infrastructure tests, install the unmodified [CI candidate](pkg/README.md#candidate-builds)
from the PR run. Verify its checksum and record the workflow run, artifact,
source SHA, environment, result and cleanup. Verify release-specific claims
against the published package.

## Validate your change

For Python changes, test against an editable Core install (`python -m pip install -e .`).
Use `HYOPS_STRICT_PLUGINS=1` when testing driver or validator registration.

## Write an adapter

Use the [process protocol](hyops/controller/README.md#process-adapters) and
[recorder example](tools/ci/tests/fixtures/continuity-adapter/). Package the
executable separately. Include a sample contract and tests for successful
dispatch and refusal before mutation.

Run conformance from the repository root with Docker, Bash, Python 3.12 with
`venv`, and the kind and kubectl versions in the
[toolchain lock](tools/setup/requirements/toolchain.lock):

```sh
bash tools/ci/check-continuity-api.sh
```

The suite installs the example independently and exercises the bound executor
against a disposable kind cluster.

## Contribution licence

Unless stated otherwise, contributions are provided under the
[Apache-2.0 licence](LICENSE).
