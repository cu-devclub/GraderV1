#!/usr/bin/env bash
set -euo pipefail

die() { echo "[entrypoint] $*" >&2; exit 1; }

: "${DOMAIN_NAME:?DOMAIN_NAME is required}"
: "${ACME_EMAIL:?ACME_EMAIL is required}"
[ -n "${APISIX_ADMIN_KEY:-}" ] || die "APISIX_ADMIN_KEY is required"
[ "$APISIX_ADMIN_KEY" != edd1c9f034335f136f87ad84b625c8f1 ] ||
    die "APISIX_ADMIN_KEY is APISIX's public default, generate your own"
[[ $APISIX_ADMIN_KEY =~ ^[A-Za-z0-9_-]{16,}$ ]] ||
    die "APISIX_ADMIN_KEY must be 16+ characters of A-Z a-z 0-9 _ -"

/opt/grader/bootstrap.sh &
exec /docker-entrypoint.sh docker-start
