#!/bin/bash
set -eu
case "${SSH_ORIGINAL_COMMAND-}" in
  health|update|jetbackup) exec /usr/bin/sudo -n /usr/local/sbin/duplika-update-control "$SSH_ORIGINAL_COMMAND";;
  *) exit 64;;
esac
