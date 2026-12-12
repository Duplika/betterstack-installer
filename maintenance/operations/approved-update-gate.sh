#!/bin/bash
set -eu
case "${SSH_ORIGINAL_COMMAND-}" in
  health) exec /usr/bin/sudo -n /usr/local/sbin/duplika-update-control health ;;
  *) [[ $SSH_ORIGINAL_COMMAND =~ ^approved-1:([1-9][0-9]*):(update|jetbackup)$ ]] || exit 64
     exec /usr/bin/sudo -n /usr/local/sbin/duplika-update-control "${BASH_REMATCH[2]}" ;;
esac
