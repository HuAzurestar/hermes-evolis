#!/bin/sh
# Run once after upgrading, with the selected Profile stopped and backed up.
set -eu

if [ "$#" -ne 2 ] || [ "$1" != '--quiesced-and-backed-up' ]; then
    printf '%s\n' 'Usage: sh scripts/start-after-trajectory-upgrade.sh --quiesced-and-backed-up PROFILE' >&2
    exit 2
fi

profile=$2
case "$profile" in
    ''|[!a-z0-9]*|*[!a-z0-9_-]*)
        printf '%s\n' 'Supply an explicit managed Profile name.' >&2
        exit 2
        ;;
esac

# A failed rebuild must leave the service stopped; do not start on failure.
evolis trajectory compact --profile "$profile"
exec evolis up --profile "$profile"
