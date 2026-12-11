#!/usr/bin/env bash
# Shared Actions Runner release pin. Platform archives have different bytes,
# so each platform keeps its own digest while all recipes use one version.
# shellcheck disable=SC2034 # sourced by provider scripts that consume the pins

TARTCI_ACTIONS_RUNNER_VERSION="2.338.2"
TARTCI_ACTIONS_RUNNER_MACOS_SHA256="25a065af409ffa317ab4d5a3b614dd15fc9c40f2172bc1b35a1b1258e919a388"
TARTCI_ACTIONS_RUNNER_LINUX_ARM64_SHA256="670adb2f268fe21dcbb58b3db0e0aa9d5b3bddfe2c651481336e561ff86de945"
