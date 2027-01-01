# Hardened Rootless / Read-Only Database Verification Images

Official `postgres:16.4-alpine`, `mysql:8.0.39`, and `mongo:7.0.14` entrypoints
require root privileges (`chown` / user-switching) and writable root filesystems
during startup, so ASCEN Engine refuses to run them under UID `65534:65534`,
`--read-only`, and `--cap-drop ALL`.

These Dockerfiles define reproducible, **pre-initialized** rootless images that
start directly as UID `65534:65534` with `--read-only` and scoped `--tmpfs`
mounts only — zero runtime `chown`, zero root entrypoint, zero capabilities.

ASCEN Engine **never** auto-pulls or auto-builds these images. Operators may
build them explicitly when Docker is available:

```bash
docker build -f Dockerfile.postgres -t ascen-hardened-postgres:16.4 .
docker build -f Dockerfile.mysql -t ascen-hardened-mysql:8.0.39 .
docker build -f Dockerfile.mongo -t ascen-hardened-mongo:7.0.14 .
```
