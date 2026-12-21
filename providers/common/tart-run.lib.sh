#!/usr/bin/env bash

tartci_tart_run_options() {
  local help
  if ! help="$(tart run --help 2>&1)" ||
     ! grep -Eq '^[[:blank:]]*--no-graphics([[:space:]]|$)' <<< "$help"; then
    printf '%s\n' 'TartCI could not read tart run --help.' >&2
    return 1
  fi
  if grep -Eq '^[[:blank:]]*--no-audio([[:space:]]|$)' <<< "$help"; then
    printf '%s\n' --no-audio
  else
    printf '%s\n' 'Tart does not support --no-audio. Audio pass-through may be active.' >&2
  fi
}
