#!/usr/bin/env bash
# Shared Actions Runner release pin. Platform archives have different bytes,
# so each platform keeps its own digest while all recipes use one version.
# shellcheck disable=SC2034 # sourced by provider scripts that consume the pins

TARTCI_ACTIONS_RUNNER_VERSION="2.339.1"
TARTCI_ACTIONS_RUNNER_MACOS_SHA256="7858ee3f0b31047857e4d2a5ab1858ac57dc585152033cc3c806434376826962"
TARTCI_ACTIONS_RUNNER_LINUX_ARM64_SHA256="e281e58381a03c67a5f4387b0323ac57c879e24872a46e14570b1ef0690f49d0"
