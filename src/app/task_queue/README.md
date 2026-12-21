# Task queue

This package owns Redis broker wiring and Taskiq entry points. Research and SEC
messages carry durable job identities; their records and lifecycle remain in
Postgres. [Runtime configuration](../../../docs/runtime-configuration.md)
owns deployment and provider-admission prerequisites.

The provider-free `readiness_probe` checks actual queue execution for operators.
Probe task IDs use the reserved `deployment-readiness:` prefix. Their results
expire atomically after 60 seconds, including late completion after a caller
timeout. Ordinary analysis-result retention is unchanged. Container periodic
health checks inspect dependencies without queuing probes behind long jobs.
