# livecode-runner

A Falcon-compatible code runner for Frappe Learning's programming exercises.
Speaks the exact contract the LMS expects: `POST /exec` for server-side
verdicts, `/static/livecode.js` + `WS /ws` for the browser. Every program runs
in an ephemeral sibling Docker container: no network, no capabilities, capped
CPU/memory/PIDs, non-root, killed after 10 seconds.

Deployed per the ConcreteInfo estate standard: the container mounts the host
docker socket (with the host docker group added) and only this service holds it.
