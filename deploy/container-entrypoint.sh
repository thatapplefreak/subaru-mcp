#!/bin/sh
# Load Docker secrets into the environment, then start the HTTP server.
# Values already in the environment win, matching the host process.
set -eu

secrets_dir=/run/secrets
runtime_env=/tmp/subaru-mcp-secrets.env

copy_secret() {
    key=$1
    file=$2
    # Do not override a value the process already has.
    eval "current=\${$key-}"
    if [ -n "$current" ]; then
        return 0
    fi
    if [ -f "$file" ]; then
        value=$(cat "$file")
        export "$key=$value"
    fi
}

if [ -d "$secrets_dir" ]; then
    if [ -f "$secrets_dir/secrets.env" ] && [ -z "${SUBARU_MCP_ENV_FILE-}" ]; then
        umask 077
        cat "$secrets_dir/secrets.env" > "$runtime_env"
        SUBARU_MCP_ENV_FILE=$runtime_env
        export SUBARU_MCP_ENV_FILE
    fi
    for key in \
        OP_SERVICE_ACCOUNT_TOKEN \
        SUBARU_USERNAME \
        SUBARU_PASSWORD \
        SUBARU_PIN \
        SUBARU_MCP_GITHUB_CLIENT_ID \
        SUBARU_MCP_GITHUB_CLIENT_SECRET \
        MEROSS_EMAIL \
        MEROSS_PASSWORD
    do
        copy_secret "$key" "$secrets_dir/$key"
    done
fi

exec subaru-mcp --transport http
