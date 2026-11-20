#!/bin/sh
set -eu

repo=$1
revision=$2
destination=$3

export GIT_TERMINAL_PROMPT=0

if [ -s /run/secrets/github_token ]; then
    # Git calls the helper only for GitHub. Read the token from the mount
    # when needed so it never enters a URL, Git config, or a command argument.
    export GIT_CONFIG_COUNT=4
    export GIT_CONFIG_KEY_0=credential.helper GIT_CONFIG_VALUE_0=
    export GIT_CONFIG_KEY_1=credential.https://github.com.helper
    export GIT_CONFIG_VALUE_1='!f() { if [ "$1" = get ]; then printf "username=x-access-token\npassword=%s\n" "$(cat /run/secrets/github_token)"; fi; }; f'
    export GIT_CONFIG_KEY_2=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_2=git@github.com:
    export GIT_CONFIG_KEY_3=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_3=ssh://git@github.com/
# BuildKit can set SSH_AUTH_SOCK even when no agent was forwarded.
elif [ -S "${SSH_AUTH_SOCK:-}" ]; then
    export GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/run/tool-build/github_known_hosts -o GlobalKnownHostsFile=/dev/null'
    export GIT_CONFIG_COUNT=1
    export GIT_CONFIG_KEY_0=url.ssh://git@github.com/.insteadOf GIT_CONFIG_VALUE_0=https://github.com/
fi

if ! git clone -- "$repo" "$destination"; then
    if [ ! -s /run/secrets/github_token ] && [ ! -S "${SSH_AUTH_SOCK:-}" ]; then
        echo 'For private GitHub sources, forward your SSH agent or supply the github_token build secret. See README.md.' >&2
    fi
    exit 1
fi

git -C "$destination" checkout --detach "$revision"
if [ "${4:-}" = --submodules ]; then
    git -C "$destination" submodule update --init --recursive
fi
