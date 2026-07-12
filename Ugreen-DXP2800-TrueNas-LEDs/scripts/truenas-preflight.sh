#!/usr/bin/env bash
set -euo pipefail

expected_model="DXP2800"

model=$(cat /sys/class/dmi/id/product_name)
version=$(cat /etc/version)
kernel=$(uname -r)

printf 'Model:          %s\n' "$model"
printf 'TrueNAS:        %s\n' "$version"
printf 'Kernel:         %s\n' "$kernel"

if [[ "$model" != "$expected_model" ]]; then
    printf 'ERROR: unsupported model\n' >&2
    exit 1
fi

printf '\nPCI SMBus controller:\n'
lspci -nnk | sed -n '/SMBus/,+4p'

printf '\nRelevant modules:\n'
lsmod | grep -E '^(i2c_dev|i2c_i801|i2c_smbus|led_ugreen)' || true

printf '\nRegistered I2C adapters:\n'
find -L /sys/bus/i2c/devices \
    -maxdepth 2 \
    -type f \
    -name name \
    -print \
    -exec cat {} \; 2>/dev/null

printf '\nUserspace I2C device nodes:\n'
find /dev \
    -maxdepth 1 \
    -type c \
    -name 'i2c-*' \
    -ls 2>/dev/null

if [[ -d /sys/module/led_ugreen ]] || \
   grep -q '^led_ugreen ' /proc/modules 2>/dev/null; then
    printf 'ERROR: conflicting UGREEN LED kernel module is loaded\n' >&2
    exit 1
fi
