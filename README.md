# thtop

An htop-like process tree viewer for the terminal, with one-key kill of a process and all its descendants. Python, built on Textual and psutil.

## Platform

macOS and Linux. Kill uses POSIX signals (SIGTERM, SIGKILL), so Windows is not supported.

## Install

```
uv tool install git+https://github.com/marcelcarabin/thtop
thtop
```

Or run from a checkout without installing:

```
uv run thtop
```

Requires Python 3.10 or later.

## Keys

- `↑` `↓` `PgUp` `PgDn`: move
- `/`: filter by name, command, PID or port; `Esc` clears the filter
- `k`: kill tree (SIGTERM, then SIGKILL after a 3 s grace period)
- `K`: kill tree with SIGKILL (`-9`)
- `c` `m` `p` `n`: sort by CPU, memory, PID, name
- `t`: tree or flat view
- `u`: my processes or all processes
- `i`: detail panel
- `Space`: pause refresh
- `r`: refresh now
- `?`: help
- `q`: quit

## Tree kill

`k` and `K` act on the selected process and every descendant. Children are signalled first, then the parent. A confirmation dialog appears before anything is sent (`y` or `Enter` to confirm).

Guards:

- thtop refuses to kill itself and PID 1.
- Each process's start time is recorded in the snapshot. Right before a signal is sent to the root or to any descendant, the live process is checked to have the same start time. If the PID now belongs to a different process, it is skipped and the status message reports the count.
- Processes you are not allowed to signal are reported as permission denied, not retried.
- With `k`, processes still alive after the grace period get SIGKILL.

## License

MIT. See [LICENSE](LICENSE).
