# lease-tool

`lease-tool` lets jobs on one host take turns with a shared resource, such as a test device or a serial port. A job claims a lease and gets a token. It uses the token to check, renew and release the lease. Leases expire after a TTL so that a crashed job does not block the resource forever.

Leases are advisory. The tool cannot stop a process or take a device away from it. Every job that uses the resource must claim it first and give it up when told to.

## Requirements

- Linux or macOS
- Python 3.9 or later, with the standard `sqlite3` module
- Git 2.31 or later, only for the default store inside a repository

Tested on Ubuntu 24.04.5 (x86_64, Python 3.12.3, Git 2.43.0) and macOS 26.5.2 (arm64, system Python 3.9.6, Apple Git 2.50.1).

## Install

```sh
mkdir -p ~/.local/bin
install -m 755 lease-tool ~/.local/bin/lease-tool
export PATH="$HOME/.local/bin:$PATH"
```

## Usage

```sh
set -eu
export LEASE_RESOURCE=test-device LEASE_HOLDER=firmware-build

token=$(lease-tool claim --ttl 900)
trap 'lease-tool release --token "$token" >&2' EXIT
./run-device-test
```

Set the TTL longer than the job needs. For long jobs, run `renew` before the lease expires and `check` before each phase. Stop the job when `check` fails.

If the resource is busy, `claim` exits 1 and reports the current holder and the seconds left. Claims do not queue, so the caller decides when to retry.

| Command | Behavior |
| --- | --- |
| `claim` | Print a new token. Fail if another lease is active. |
| `claim --force` | Take over an active lease and print a new token. The previous holder keeps running until its next `check`. |
| `renew --token T` | Restart the TTL. Keep the TTL and note unless you pass `--ttl` or `--note`. |
| `check --token T` | Succeed if this holder and token own the active lease. |
| `release --token T` | Delete the lease. Succeed if there is no lease. Fail if another claim replaced it. |
| `status` | Print the store path and every lease, held or expired. Use `--resource` to show one resource. |

Exit status: 0 for success, 1 for refusal, 2 for invalid arguments, and 3 for a store or clock error. Tokens and successful results go to stdout. Refusals and errors go to stderr.

## Configuration

| Flag | Environment | Meaning |
| --- | --- | --- |
| `--lease-dir` | `LEASE_DIR` | Absolute path to an existing directory that holds the store. The default is `lease-tool/` in the repository's common Git directory. |
| `--resource` | `LEASE_RESOURCE` | Resource name, folded to lowercase. `status` reads only the flag. |
| `--holder` | `LEASE_HOLDER` | Case-sensitive job label. Every command except `status` needs it. |
| `--ttl` | `LEASE_TTL` | Lease length in seconds, from 30 to 86400. A claim defaults to 900. `renew` reads only the flag. |

Flags override environment variables. Use `--env-prefix BENCH_` on every call to read `BENCH_DIR`, `BENCH_RESOURCE` and so on instead. Resource and holder names are 1 to 128 ASCII letters, digits, dots, underscores or hyphens. `.` and `..` are not allowed.

## Choosing a store

Jobs only coordinate if they use the same store. The two jobs below can both get a lease on the same device:

- **Separate clones or submodules.** The default store belongs to one repository and is shared by all of its worktrees. Another clone, or a submodule, has its own Git directory and so its own store.
- **The wrong working directory.** With no lease directory set, the tool picks the store from the current directory's repository.
- **Different settings.** A job that sets `BENCH_DIR` but forgets `--env-prefix BENCH_` falls back to the Git default. A job that runs under another account, for example under `sudo`, may resolve `$HOME` to a different path.

Set `LEASE_DIR` in every job unless all of them run from worktrees of one repository. `lease-tool` does not create an explicit lease directory, so a mistyped path fails instead of starting a second store. `status` prints the store path, which you can compare across jobs.

```sh
mkdir -m 700 -p ~/.local/state/lease-tool
export LEASE_DIR="$HOME/.local/state/lease-tool"
```

The default directory is created with mode 0700. To share a store between accounts, create the directory with a common group and mode 2770, and run every job with umask 002. Anyone who can read the database can read the tokens. Anyone who can write to it can take over a lease.

## Audit log

Every claim, renewal and release is added to the `events` table in the database that `status` prints. A claim that replaces someone else's lease records `previous_holder`. Its event is `forced-claim` if the lease was still active, or `claim` if it had expired. `absent-release` records a release when there was no lease, for example a second release. The table is never pruned.

```sh
sqlite3 /path/to/leases.sqlite3 \
  "SELECT datetime(at, 'unixepoch'), event, resource, holder, previous_holder, note
   FROM events ORDER BY id DESC LIMIT 20"
```

## Limitations

- **No fairness.** A holder can keep renewing, or can force a claim, and starve other jobs. Claims do not queue and there is no priority. A greedy or runaway job blocks others for as long as it keeps renewing.
- **Crashes block until expiry.** `trap ... EXIT` does not run after `SIGKILL`, an out-of-memory kill or a power loss. The lease stays active until its TTL runs out, so keep TTLs short and renew instead.
- **No authentication.** Holder labels are not verified. Any job that can write to the store can force a claim.
- **One host.** Keep the store on a local filesystem. SQLite locking is not reliable on network filesystems.
- **Sleep counts toward the TTL.** A lease can expire while the host is asleep. After a wake, run `check` before you continue.
- **A reboot ends every lease.** Leases are tied to the boot session, so after a reboot they show as expired.

## Tests

```sh
python3 -m unittest -v
```

The tests use temporary stores and need Git.

## License

[MIT License](LICENSE)

> Copyright (c) 2026 Betzpfs
>
> Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
