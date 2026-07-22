#!/bin/zsh
[[ -f "$HOME/Library/Application Support/AGI/vertical-federation/mode.env" ]] && source "$HOME/Library/Application Support/AGI/vertical-federation/mode.env"
set -u
setopt NULL_GLOB

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

source "/Users/joeltroutii/Library/Application Support/SUMMON/locks/field-writer-turnstile-restored.zsh"

source_name="${1:-unknown}"

_turnstile_acquire "$source_name"

/bin/zsh "/Users/joeltroutii/Library/Application Support/SUMMON/worker-farm/bin/generic-runner.core-restored.zsh" "$@"
runner_rc=$?

_turnstile_release

exit $runner_rc
