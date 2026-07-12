# UGREEN DXP2800 LEDs on TrueNAS SCALE

Safety-focused research utility for reading and validating the front-panel LED
controller of a **UGREEN NASync DXP2800** running **TrueNAS SCALE 25**.

The project uses the stock Linux `i2c-dev` userspace interface. It does not
require TrueNAS Developer Mode, `apt`, a custom kernel module, or modifications
to `/usr`, `/etc/systemd/system`, or `/lib/modules`.

> [!CAUTION]
> This is alpha hardware-control software based on a community
> reverse-engineered protocol. It is not officially supported by UGREEN or
> iXsystems. Run the read-only probe first. Do not run the experimental write
> test until the probe returns a valid, nonzero checksummed status response.

## Current scope

Included:

- offline protocol known-answer tests;
- strict DXP2800 and Intel I801 hardware discovery;
- kernel-driver and I²C-address conflict detection;
- read-only status queries for power, network, Disk 1, and Disk 2;
- packet builders for brightness, RGB, on/off, blink, and breath;
- unit tests including the nonzero-LED-ID checksum edge case;
- one explicitly gated live write test:
  - temporarily change only the power LED RGB;
  - poll result register `0x80`;
  - read the status back;
  - restore the original RGB;
  - require byte-exact final status equality;
- a crash-safe, boot-scoped recovery journal;
- same-boot power-RGB recovery.

Not included yet:

- a persistent status daemon;
- automatic ZFS-health, disk-activity, or network-activity display;
- automatic startup of hardware queries or writes;
- arbitrary I²C register access;
- automatic recovery across reboots.

A permanent daemon should only be added after the read probe and first RGB
round trip succeed on the real DXP2800.

## Hardware validation

This project was designed from testing on:

| Item | Validated value |
|---|---|
| Hardware | UGREEN DXP2800 |
| TrueNAS | 25.10.4 |
| Kernel | `6.12.91-production+truenas` |
| SMBus PCI device | Intel Alder Lake-N SMBus `8086:54a3` |
| Kernel driver | `i801_smbus` / `i2c_i801` |
| Adapter | `SMBus I801 adapter at efa0` |
| Adapter number during test | `i2c-0` |
| Expected controller address | `0x3a` |

The program does **not** hardcode `i2c-0`. It searches sysfs and requires
exactly one adapter whose name begins with `SMBus I801 adapter`.

## Upstream projects

This work draws protocol and integration lessons from three main projects:

1. [`miskcoo/ugreen_leds_controller`](https://github.com/miskcoo/ugreen_leds_controller)  
   Primary userspace and kernel-module protocol implementation. It documents
   DXP2800 support, address `0x3a`, status responses, checksums, commands, and
   LED IDs.

2. [`deseven/ugreen_leds_ethutild`](https://github.com/deseven/ugreen_leds_ethutild)  
   DXP2800-specific userspace daemon demonstrating that useful LED control can
   be implemented through standard `i2c-dev` without the custom UGREEN kernel
   module.

3. [`0x556c79/install_ugreen_leds_controller`](https://github.com/0x556c79/install_ugreen_leds_controller)  
   TrueNAS-oriented installer whose persistence, dry-run, uninstall, and update
   handling informed this design. This project deliberately does **not** adopt
   its out-of-tree kernel-module and appliance-OS modification approach.

Additional packet examples were compared with the protocol documentation in:

- [`meyergru/ugreen_dxp8800_leds_controller`](https://github.com/meyergru/ugreen_dxp8800_leds_controller)

## Safety position

### Recommended

- stock TrueNAS `i2c-dev`;
- userspace-only access;
- exact model and adapter checks;
- only address `0x3a`;
- no full I²C bus scan;
- no `I2C_SLAVE_FORCE`;
- all custom files under a ZFS dataset in `/mnt`;
- root-owned journal directory;
- source pinning and hash verification before persistent deployment;
- staged validation: read, packet tests, one RGB round trip, then daemon work.

### Avoid

- `apt install` or TrueNAS Developer Mode;
- installing custom files under `/usr`, `/etc`, or `/lib/modules`;
- loading `led_ugreen` while using a userspace controller;
- complete `i2cdetect` scans;
- concurrent use of this program, `ugreen_leds_cli`, `i2cset`, or another LED
  daemon;
- blindly restoring a journal from a previous boot.

## Protocol summary

### LED IDs

| LED | ID | Status register |
|---|---:|---:|
| Power | `0` | `0x81` |
| Network | `1` | `0x82` |
| Disk 1 | `2` | `0x83` |
| Disk 2 | `3` | `0x84` |

Status register:

```text
0x81 + LED_ID
```

### Status response

The controller returns 11 bytes:

```text
MODE BRIGHTNESS R G B TOTAL_H TOTAL_L ON_H ON_L SUM_H SUM_L
```

Example:

```text
02 b4 ff 00 ff 03 e8 01 90 04 30
```

decodes as:

- mode `2`: blink;
- brightness `180`;
- RGB `255, 0, 255`;
- total period `1000 ms`;
- on period `400 ms`;
- off period `600 ms`;
- checksum `0x0430`.

The checksum is the 16-bit sum of the first nine bytes, stored high byte first.

A zero checksum can represent an all-zero state, but the initial compatibility
gate rejects it as ambiguous. `probe --allow-zero-checksum` exists only for
deliberate investigation.

### Write commands

| Operation | Command |
|---|---:|
| Brightness | `0x01` |
| RGB | `0x02` |
| On/off | `0x03` |
| Blink | `0x04` |
| Breath | `0x05` |

Source-verified on/off polarity:

```text
0 = off
1 = on
```

Two raw `i2cset` comments in upstream documentation have historically appeared
reversed. The userspace source, kernel-module source, and protocol table agree
on the mapping above.

### Write packet

The I²C command/register is the LED ID. The payload contains 12 bytes:

```text
LED_ID a0 01 00 00 OP P1 P2 P3 P4 SUM_H SUM_L
```

The checksum covers payload offsets `1..9`; it excludes the first payload byte
containing the LED ID.

This matters for nonzero LED IDs. A builder that sums the finished payload
would pass power-LED tests but fail for network and disk LEDs.

Known-answer vectors:

```text
Power on:
register 00
payload  00 a0 01 00 00 03 01 00 00 00 00 a5

Network on:
register 01
payload  01 a0 01 00 00 03 01 00 00 00 00 a5

Disk 1 RGB 12:34:56:
register 02
payload  02 a0 01 00 00 02 12 34 56 00 01 3f
```

## Repository layout

```text
.
├── README.md
├── SECURITY.md
├── pyproject.toml
├── ugreen_leds.py
├── scripts/
│   ├── truenas-post-init.sh.example
│   └── truenas-preflight.sh
└── tests/
    └── test_protocol.py
```

The main utility is intentionally a single Python file so it can be reviewed
and copied to a persistent TrueNAS dataset without installing a package.

## Installation on TrueNAS

Choose a dedicated dataset, for example:

```text
/mnt/ssd-pool/system/ugreen-truenas-leds
```

The dataset must be a root-owned Generic/POSIX dataset (POSIX ACL type),
not an SMB-preset dataset. SMB datasets use NFSv4 ACLs: inherited NFSv4
access entries are not visible in the POSIX mode bits this tool validates,
and a Restricted ACL mode can reject `chmod` outright. Place the recovery
journal on a directory tree with no additional ACL entries; the tool's
owner/mode checks are not intended to validate arbitrary inherited NFSv4
ACLs.

Copy the repository there and secure it:

```bash
sudo chown -R root:root /mnt/ssd-pool/system/ugreen-truenas-leds
sudo chmod 0755 /mnt/ssd-pool/system/ugreen-truenas-leds
sudo chmod 0755 /mnt/ssd-pool/system/ugreen-truenas-leds/ugreen_leds.py
```

Create and secure the state directory:

```bash
sudo mkdir -p /mnt/ssd-pool/system/ugreen-truenas-leds/state
sudo chown root:root /mnt/ssd-pool/system/ugreen-truenas-leds/state
sudo chmod 0700 /mnt/ssd-pool/system/ugreen-truenas-leds/state
```

Do not use `pip install` on the TrueNAS appliance OS. The script uses only the
Python standard library and can be run directly.

## 1. Run offline tests

No root and no hardware access are required:

```bash
python3 ugreen_leds.py self-test
python3 -m unittest discover -s tests -v
```

Expected self-test vectors include:

```text
power/on packet
network/on checksum excludes LED ID
disk1/RGB multi-parameter packet
documented status response
```

## 2. Inspect the system

```bash
bash scripts/truenas-preflight.sh
```

The relevant adapter should resemble:

```text
SMBus I801 adapter at efa0
```

## 3. Load the stock userspace interface

Runtime-only:

```bash
sudo modprobe -v i2c-dev
```

This should load the module from the current TrueNAS kernel tree and create
`/dev/i2c-*` device nodes.

Rollback:

```bash
sudo modprobe -r i2c-dev
```

Do not force removal if another process is using it.

## 4. Run the read-only probe

Start with the power LED only:

```bash
sudo python3 ugreen_leds.py probe --led power
```

JSON output:

```bash
sudo python3 ugreen_leds.py probe --led power --json
```

After the power response passes, inspect all four registers:

```bash
sudo python3 ugreen_leds.py probe --led all
```

A successful read proves:

- correct I801 adapter discovery;
- access to address `0x3a`;
- fixed-length status transaction compatibility;
- recognized response layout;
- matching checksum for that response.

It does **not** prove write acceptance, `0x80` semantics, or restoration.

## 5. Experimental power-RGB round trip

Only proceed after the read probe returns a valid, nonzero checksum.

The command:

- runs packet known-answer tests in the active process;
- acquires `/run/ugreen-leds/controller.lock`;
- validates model, adapter, kernel conflicts, and address ownership;
- reads and captures the original power status;
- durably writes `restore-pending.json`;
- sends exactly one temporary RGB write;
- waits 100 ms between controller operations;
- requires result register `0x80 == 1`;
- reads the changed status;
- verifies that only RGB changed;
- restores the original RGB exactly once;
- requires byte-exact final status equality;
- stores `last-completed.json`.

Example:

```bash
sudo python3 ugreen_leds.py roundtrip-rgb \
  --rgb 00ff00 \
  --journal-dir /mnt/ssd-pool/system/ugreen-truenas-leds/state \
  --execute \
  --acknowledge "I UNDERSTAND THIS WRITES THE LED CONTROLLER"
```

The test performs no automatic write retry. If a write is ambiguous, it
attempts one restoration and reports the result.

## Recovery after interruption

Show the journal:

```bash
python3 ugreen_leds.py journal-show \
  --journal-dir /mnt/ssd-pool/system/ugreen-truenas-leds/state
```

Recover a pending **same-boot** power-RGB transaction:

```bash
sudo python3 ugreen_leds.py recover-power-rgb \
  --journal-dir /mnt/ssd-pool/system/ugreen-truenas-leds/state \
  --execute \
  --acknowledge "I UNDERSTAND THIS WRITES THE LED CONTROLLER"
```

Automated recovery for the initial validation restores only the original
power-LED RGB. If an RGB command unexpectedly alters another status field,
the program retains the pending journal and refuses to guess at a
multi-command restoration; that situation requires manual inspection.

The recovery command refuses a journal created during a different Linux boot.
A stale previous-boot journal must be inspected manually; it is not replayed
automatically.

## Crash consistency

Before the first write, the journal is:

1. written to a new temporary file with `O_EXCL`;
2. created without following symlinks;
3. flushed with `fsync`;
4. atomically renamed to `restore-pending.json`;
5. committed with a parent-directory `fsync`.

The journal records:

- schema and packet format versions;
- executing project version;
- Linux boot ID;
- DXP2800 model;
- adapter and bus at capture time;
- controller address;
- raw and decoded original status;
- requested temporary RGB.

Raw status bytes are forensic and comparative data. They are never replayed as
write packets because the read and write formats differ.

## Conflict handling

The program refuses operation when:

- `/sys/module/led_ugreen` exists;
- `led_ugreen` appears in `/proc/modules`;
- an I²C client already exists at `<bus>-003a`;
- normal `I2C_SLAVE` reports the address busy.

The code never uses `I2C_SLAVE_FORCE`.

A file lock cannot stop non-cooperating tools. Do not manually run `i2cset`,
`ugreen_leds_cli`, another copy of a different controller, or a custom kernel
driver at the same time.

## TrueNAS startup

The included `scripts/truenas-post-init.sh.example` loads only the stock
`i2c-dev` module and runs offline self-tests. It performs no controller query
or write.

Do not enable it until the manual read probe succeeds. Replace its dataset
path before considering a TrueNAS Post Init task.

A future daemon should be launched from `/mnt` through the TrueNAS
Init/Shutdown task mechanism or a transient service. It should not install
persistent service files into the appliance OS.

## Why not use the kernel-module installer unchanged?

The existing TrueNAS installer is useful research, but it:

- deploys an out-of-tree kernel module;
- writes into `/lib/modules`, `/usr`, and `/etc/systemd/system`;
- must track exact TrueNAS kernel builds;
- may need reinstallation after updates;
- increases the impact of a controller bug from a userspace process to the
  kernel.

The userspace-only approach minimizes the attack surface and makes rollback:

```text
stop process
disable startup task
remove the dataset directory
unload i2c-dev if unused
reboot
```

## Development

Run all tests:

```bash
python3 -m unittest discover -s tests -v
```

Optional installation on a normal development Linux system:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
ugreen-leds self-test
```

Do not install the project into the TrueNAS appliance OS; run the single file
from `/mnt` there.

## Next milestone

After real hardware produces:

1. valid read-only status bytes for the intended LEDs; and
2. a successful journal-guarded power-RGB round trip;

the next milestone is a separate status daemon that can map:

- `zpool status -x` to fault indication;
- `/sys/block/<device>/stat` deltas to disk activity;
- network carrier and byte counters to the network LED.

That daemon should remain userspace-only, state-based, rate-limited, and
restricted to named high-level operations.

## Disclaimer

Use at your own risk. Keep current backups and test on a non-production NAS
first. Although the documented transactions target a dedicated LED controller,
raw I²C access is a real hardware operation and cannot honestly be described as
zero-risk.
