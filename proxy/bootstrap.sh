#!/usr/bin/env bash
# Brings APISIX (etcd) to the state described in git and keeps the ACME timer
# running. Runs inside the proxy container on every start, and is idempotent.
set -uo pipefail

ADMIN=http://127.0.0.1:9180/apisix/admin
CONTROL=http://127.0.0.1:9090/v1/plugin/acme
CONF=${GRADER_CONF_DIR:-/opt/grader}
DIRECTORY=${ACME_DIRECTORY_URL:-https://acme-v02.api.letsencrypt.org/directory}
INTERVAL=${ACME_CHECK_INTERVAL:-21600}
THRESHOLD=$((30 * 86400))

umask 077
TMP=$(mktemp -d)
BODY=$TMP/body

log() { echo "[bootstrap] $*" >&2; }

# admin METHOD PATH [json on stdin] -> prints the status code, response in $BODY
admin() {
    local data=()
    [ "$1" = PUT ] && data=(--data-binary @-)
    curl -sS -m 30 -o "$BODY" -w '%{http_code}' -X "$1" \
        -H @<(printf 'X-API-KEY: %s\n' "$APISIX_ADMIN_KEY") \
        "${data[@]}" "$ADMIN$2"
}

put() {
    local code
    code=$(admin PUT "$1")
    case $code in
        # the response echoes keys: do not leave it on disk
        200 | 201)
            : >"$BODY"
            return 0
            ;;
    esac
    # never print the body: it can echo the request (keys)
    log "PUT $1 failed with status $code: $(jq -r '.error_msg // empty' "$BODY" 2>/dev/null | head -c 300)"
    return 1
}

# remove anything that is not in git
prune() {
    local kind=$1 keep=$2 id
    [ "$(admin GET "/$kind")" = 200 ] || return 1
    for id in $(jq -r '.list[]?.value.id? // empty' "$BODY"); do
        grep -qxF -- "$id" <<<"$keep" || admin DELETE "/$kind/$id" >/dev/null
    done
}

apply_routes() {
    local id routes rules=edge files=("$CONF/routes.json")
    if [ "${MONITORING_ENABLED:-false}" = true ]; then
        files+=("$CONF/routes.monitoring.json")
        rules=$'edge\nprometheus'
    fi
    routes=$(jq -cs 'add' "${files[@]}") || return 1
    jq -n --rawfile fn "$CONF/edge.lua" \
        '{plugins: {"serverless-pre-function": {phase: "rewrite", functions: [$fn]}}}' \
        | put /global_rules/edge || return 1
    if [ "$rules" != edge ]; then
        echo '{"plugins": {"prometheus": {}}}' | put /global_rules/prometheus || return 1
    fi
    for id in $(jq -r 'keys[]' <<<"$routes"); do
        jq -c --arg id "$id" '.[$id]' <<<"$routes" | put "/routes/$id" || return 1
    done
    prune routes "$(jq -r 'keys[]' <<<"$routes")" || return 1
    prune global_rules "$rules" || return 1
}

# true when the stored account belongs to the configured CA
have_account() {
    [ "$(admin GET /plugin_metadata/acme)" = 200 ] &&
        jq -e --arg uri "$DIRECTORY" '.value | .api_uri == $uri and (.account_kid // "") != ""' "$BODY" >/dev/null
    local rc=$?
    : >"$BODY" # holds the account key
    return $rc
}

apply_metadata() {
    local code old='{}'
    code=$(admin GET /plugin_metadata/acme)
    case $code in
        200) old=$(jq -c --arg uri "$DIRECTORY" \
            '.value | if .api_uri == $uri then {account_key, account_kid} | with_entries(select(.value != null)) else {} end' "$BODY") ;;
        404) ;;
        *) return 1 ;;
    esac
    # through stdin: the account key must not show up in the process list
    printf '%s' "$old" | jq -c --arg uri "$DIRECTORY" --arg email "$ACME_EMAIL" \
        --argjson interval "$INTERVAL" --argjson threshold "$THRESHOLD" \
        '. + {api_uri: $uri, account_email: $email, renew_threshold: $threshold, renew_check_interval: $interval}' \
        | put /plugin_metadata/acme
}

# challenge_handler must be explicit: the Admin API does not store schema defaults,
# and the plugin then registers no challenge at all.
# self-signed, 1 day: already inside the threshold, so the plugin replaces it
seed_ssl() {
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=$DOMAIN_NAME" \
        -addext "subjectAltName=DNS:$DOMAIN_NAME" \
        -keyout "$TMP/key.pem" -out "$TMP/cert.pem" 2>/dev/null || return 1
    jq -n --rawfile cert "$TMP/cert.pem" --rawfile key "$TMP/key.pem" --arg sni "$DOMAIN_NAME" \
        '{cert: $cert, key: $key, snis: [$sni], acme: {enabled: true, challenge_handler: "http-01"}}' \
        | put /ssls/1
    local rc=$?
    rm -f "$TMP/key.pem" "$TMP/cert.pem"
    return $rc
}

apply_ssl() {
    local code
    code=$(admin GET /ssls/1)
    case $code in
        404)
            log "no certificate yet, seeding a temporary self-signed one"
            seed_ssl
            ;;
        200)
            if ! jq -e --arg sni "$DOMAIN_NAME" '.value.snis == [$sni]' "$BODY" >/dev/null; then
                log "DOMAIN_NAME changed, seeding a new certificate"
                seed_ssl
            elif [[ $DIRECTORY != *staging* ]] &&
                jq -r '.value.cert' "$BODY" | openssl x509 -noout -issuer | grep -q STAGING; then
                log "replacing a Let's Encrypt staging certificate"
                seed_ssl
            fi
            ;;
        # anything else: do not touch a certificate we could not read
        *) return 1 ;;
    esac
}

ensure_account() {
    have_account && return 0
    local account
    account=$(curl -sS -m 120 -X POST "$CONTROL/init") || return 1
    # the response holds the account private key: filter it, never log it
    if ! jq -e --arg uri "$DIRECTORY" '.api_uri == $uri and (.account_kid // "") != ""' <<<"$account" >/dev/null 2>&1; then
        log "ACME account registration failed: $(jq -r '.error_msg // "unexpected response"' <<<"$account" 2>/dev/null | head -c 300)"
        return 1
    fi
    jq -c '{api_uri, account_email, account_key, account_kid, renew_threshold, renew_check_interval}' <<<"$account" \
        | put /plugin_metadata/acme || return 1
    log "ACME account registered"
}

main() {
    local delay=30 reply

    until [ "$(admin GET /routes 2>/dev/null)" = 200 ]; do sleep 1; done
    until apply_routes && apply_metadata && apply_ssl; do
        log "APISIX or etcd not ready, retrying"
        sleep 5
    done
    log "routes and certificate resource applied"

    until ensure_account; do
        sleep "$delay"
        delay=$((delay * 2))
        ((delay > 600)) && delay=600
    done

    # The timer lives in worker memory and is lost on restart or reload.
    # "start" is a no-op while it is running.
    while true; do
        reply=$(curl -sS -m 30 -X POST "$CONTROL/start" 2>/dev/null)
        [[ $reply == *"now started"* ]] && log "ACME renewal timer started"
        sleep 60
    done
}

main
