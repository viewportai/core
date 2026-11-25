# Security policy

Please report vulnerabilities privately through GitHub security advisories on `viewportai/core`, not in public
issues. We aim to acknowledge reports within three working days.

In scope, because every Viewport package builds on these: a matcher that passes when it should fail or is
undecidable (a fail-open in HITL policy conditions), regex or JSONPath inputs that take super-linear time, YAML that
constructs objects, expands without bound or escapes the strict schema, JSON Schema `$ref` that reaches the network,
canonical JSON or JCS digests that two different values share, and events from one async task or thread reaching
another task's sink.
