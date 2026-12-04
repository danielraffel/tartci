#!/usr/bin/env bash

tartci_is_full_object_id() {
  [[ "${1:-}" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]
}
