#!/usr/bin/env bash
set -eu

# Vermin can report an incompatible file while returning a successful verdict.
status=0
output=$(vermin --no-config-file --no-tips --no-parse-comments --processes=4 \
    --target=3.9- --violations --exclude-regex '/(tests|_vendor)/' memvane entry hermes_adapter) || status=$?
printf '%s\n' "$output"
if [[ "$output" == *'File with incompatible versions:'* ]]; then
    exit 1
fi
exit "$status"
