# Continuity adapters

Use the guide for the adapter revision you install. For the Kubernetes bundle,
use the revision recorded in `images.json`.

- [Containerlab](containerlab/README.md): capture declared lab state,
  rehearse recovery on separate compute, and restore from the retained archive.
- [PostgreSQL](../pkg/retirement-executor/README.md): retain the approved table,
  verify the client handoff, and retire the approved source StatefulSet.

[Write an adapter](../CONTRIBUTING.md#write-an-adapter)
