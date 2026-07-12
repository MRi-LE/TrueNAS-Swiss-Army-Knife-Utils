# Security and safety policy

This project controls a community reverse-engineered I²C device and is not
officially supported by UGREEN or iXsystems.

## Safety boundaries

The utility deliberately:

- accepts only the DXP2800 DMI model;
- requires exactly one Intel I801 SMBus adapter;
- addresses only the documented controller address `0x3a`;
- uses `I2C_SLAVE`, never `I2C_SLAVE_FORCE`;
- refuses the `led_ugreen` module and an existing kernel I²C client at `0x3a`;
- exposes no arbitrary-register write command;
- restricts the first hardware write to a power-RGB round trip;
- requires an exclusive transaction lock;
- creates a durable same-boot recovery journal before writing;
- runs packet known-answer tests in the executing process before writes;
- performs no automatic retry during the initial live validation.

A file lock coordinates only cooperating instances. Do not run this utility
concurrently with `ugreen_leds_cli`, `i2cset`, another LED daemon, or the
`led_ugreen` kernel module.

## Reporting problems

Do not include TrueNAS API keys, passwords, pool contents, serial numbers, or
other private system information in a public issue.

Useful diagnostic information includes:

- TrueNAS version and kernel;
- DMI product name;
- PCI SMBus controller and kernel driver;
- I801 adapter name;
- the exact command used;
- status bytes and checksum results;
- relevant kernel log entries.

## Recovery

A pending journal is valid for automatic recovery only during the same Linux
boot. The program refuses replay after the boot ID changes.

Do not manually edit a recovery journal and then execute it.
