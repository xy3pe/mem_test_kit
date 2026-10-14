#!/usr/bin/env bash
set -eu

case "${1:-}" in
  *Username*) printf '%s\n' "${GITCODE_USERNAME:?}" ;;
  *Password*) cat "${GITCODE_TOKEN_FILE:?}" ;;
  *) exit 1 ;;
esac
