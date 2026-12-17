"""thtop - htop-like process tree viewer with one-key kill of a process and its descendants."""

from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass, field
from datetime import datetime

import psutil
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Input, Label, Static

REFRESH_SECONDS = 2.0
TERM_GRACE_SECONDS = 3.0
BAR_W = 10
FAINT = "#3b4261"


# ----------------------------------------------------------------------------- data


@dataclass
class Proc:
    pid: int
    ppid: int
    name: str
    cmdline: str
    cpu: float
    mem_mb: float
    user: str
    status: str
    started: float
    threads: int
    ports: list[int] = field(default_factory=list)
    children: list["Proc"] = field(default_factory=list)


def snapshot(ports: bool) -> dict[int, Proc]:
    procs: dict[int, Proc] = {}
    attrs = ["pid", "ppid", "name", "cmdline", "cpu_percent", "memory_info",
             "username", "status", "create_time", "num_threads"]
    for p in psutil.process_iter(attrs=attrs, ad_value=None):
        i = p.info
        cmd = " ".join(i["cmdline"]) if i["cmdline"] else (i["name"] or "")
        mem = (i["memory_info"].rss / 1048576) if i["memory_info"] else 0.0
        procs[i["pid"]] = Proc(
            pid=i["pid"],
            ppid=i["ppid"] or 0,
            name=i["name"] or "?",
            cmdline=cmd,
            cpu=i["cpu_percent"] or 0.0,
            mem_mb=mem,
            user=(i["username"] or "?").split("\\")[-1],
            status=i["status"] or "?",
            started=i["create_time"] or 0.0,
            threads=i["num_threads"] or 0,
        )
    if ports:
        try:
            for c in psutil.net_connections(kind="inet"):
                if c.status == psutil.CONN_LISTEN and c.pid in procs:
                    procs[c.pid].ports.append(c.laddr.port)
        except (psutil.AccessDenied, PermissionError):
            pass
    for pr in procs.values():
        parent = procs.get(pr.ppid)
        if parent and parent.pid != pr.pid:
            parent.children.append(pr)
    return procs


def descendants(p: Proc) -> list[Proc]:
    out: list[Proc] = []
    stack = list(p.children)
    while stack:
        c = stack.pop()
        out.append(c)
        stack.extend(c.children)
    return out


def subtree_cpu(p: Proc) -> float:
    return p.cpu + sum(c.cpu for c in descendants(p))


def subtree_mem(p: Proc) -> float:
    return p.mem_mb + sum(c.mem_mb for c in descendants(p))


def same_process(proc: psutil.Process, created: float) -> bool:
    """True if the live process still has the create_time recorded earlier (the PID was not reused)."""
    try:
        return created > 0 and abs(proc.create_time() - created) < 0.001
    except psutil.Error:
        return False


def kill_tree(pid: int, started: float, force: bool) -> tuple[int, int, list[str], int]:
    """Kill pid and all descendants (children first). `started` is the root's create_time from the snapshot.
    Every process is re-checked against its create_time right before it is signalled; mismatches are skipped.
    Returns (killed, survivors, errors, skipped)."""
    errors: list[str] = []
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return 0, 0, [], 0
    if not same_process(root, started):
        return 0, 0, [], 1
    try:
        found = root.children(recursive=True)
    except psutil.Error:
        found = []
    created: dict[int, float] = {}
    targets: list[psutil.Process] = []
    for t in found:
        try:
            created[t.pid] = t.create_time()
        except psutil.Error:
            continue
        targets.append(t)
    targets.append(root)
    created[root.pid] = started
    skipped = 0
    sig = signal.SIGKILL if force else signal.SIGTERM
    signalled: list[psutil.Process] = []
    for t in targets:
        if not same_process(t, created[t.pid]):
            skipped += 1
            continue
        try:
            t.send_signal(sig)
            signalled.append(t)
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            errors.append(f"{t.pid}: permission denied")
    gone, alive = psutil.wait_procs(signalled, timeout=1.0 if force else TERM_GRACE_SECONDS)
    if alive and not force:
        for t in alive:
            if not same_process(t, created[t.pid]):
                skipped += 1
                continue
            try:
                t.kill()
            except psutil.NoSuchProcess:
                pass
            except psutil.AccessDenied:
                errors.append(f"{t.pid}: permission denied")
        gone2, alive = psutil.wait_procs(alive, timeout=1.0)
        gone = gone + gone2
    return len(gone), len(alive), errors, skipped


# ----------------------------------------------------------------------------- rendering helpers


def bar(pct: float, width: int = BAR_W, lo: str = "green", mid: str = "yellow", hi: str = "red") -> Text:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100 * width))
    color = hi if pct >= 80 else mid if pct >= 40 else lo
    t = Text()
    t.append("▰" * filled, style=color)
    t.append("▱" * (width - filled), style=FAINT)
    return t


def fmt_mem(mb: float) -> str:
    return f"{mb / 1024:.1f}G" if mb >= 1024 else f"{mb:.0f}M"


def fmt_age(started: float) -> str:
    s = int(time.time() - started)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}"
    return f"{s // 86400}d"


STATUS_ICON = {
    "running": ("●", "green"),
    "sleeping": ("○", "dim"),
    "idle": ("○", "dim"),
    "stopped": ("■", "yellow"),
    "zombie": ("☠", "red"),
    "disk-sleep": ("◐", "blue"),
}


# ----------------------------------------------------------------------------- widgets


class Meters(Static):
    """htop-style header: CPU / MEM / SWAP bars, load, uptime, task counts."""

    DEFAULT_CSS = """
    Meters { height: 4; padding: 0 1; background: $panel; }
    """

    def update_meters(self, procs: dict[int, Proc], shown: int, paused: bool) -> None:
        ncpu = psutil.cpu_count() or 1
        cpu = psutil.cpu_percent(None)
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
        load = os.getloadavg()
        up = time.time() - psutil.boot_time()
        running = sum(1 for p in procs.values() if p.status == "running")
        w = 30

        t = Text()
        t.append("  thtop ", style="bold magenta")
        t.append("─" * 2 + " ", style="dim")
        t.append(f"{datetime.now():%H:%M:%S}", style="bold")
        t.append(f"   up {int(up // 86400)}d {int(up % 86400 // 3600):02d}:{int(up % 3600 // 60):02d}", style="dim")
        t.append(f"   load {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}", style="cyan")
        t.append(f"   tasks {len(procs)}", style="dim")
        t.append(f" ({running} running, {shown} shown)", style="dim")
        if paused:
            t.append("   ⏸ PAUSED", style="bold red")
        t.append("\n")

        t.append(" CPU ", style="bold")
        t.append("[")
        t.append_text(bar(cpu, w))
        t.append("] ")
        t.append(f"{cpu:5.1f}%", style="bold")
        t.append(f"  {ncpu} cores", style="dim")
        t.append("\n")

        t.append(" MEM ", style="bold")
        t.append("[")
        t.append_text(bar(vm.percent, w, lo="blue", mid="blue", hi="magenta"))
        t.append("] ")
        t.append(f"{fmt_mem(vm.used / 1048576)}/{fmt_mem(vm.total / 1048576)}", style="bold")
        t.append(f"  {vm.percent:.0f}%", style="dim")
        if sw.total:
            t.append("    SWP ", style="bold")
            t.append("[")
            t.append_text(bar(sw.percent, 12, lo="yellow", mid="yellow", hi="red"))
            t.append("] ")
            t.append(f"{fmt_mem(sw.used / 1048576)}", style="dim")
        self.update(t)


class Details(Static):
    """Bottom panel with info about the selected process."""

    DEFAULT_CSS = """
    Details { height: 5; padding: 0 1; background: $panel; border-top: hkey $primary 40%; }
    """

    def show(self, p: Proc | None) -> None:
        if p is None:
            self.update(Text(" no selection", style="dim"))
            return
        kids = descendants(p)
        icon, col = STATUS_ICON.get(p.status, ("?", "dim"))
        t = Text()
        t.append(f" {icon} ", style=col)
        t.append(p.name, style="bold")
        t.append(f"  pid {p.pid}  ppid {p.ppid}  user {p.user}  {p.status}", style="dim")
        t.append(f"  age {fmt_age(p.started)}  threads {p.threads}", style="dim")
        if p.ports:
            t.append("  listening ", style="dim")
            t.append(",".join(str(x) for x in sorted(set(p.ports))), style="bold green")
        t.append("\n")
        t.append(" tree ", style="dim")
        t.append(f"{len(kids)} descendant(s)", style="bold")
        t.append(f"  ∑cpu {subtree_cpu(p):.1f}%  ∑mem {fmt_mem(subtree_mem(p))}", style="dim")
        t.append("\n ")
        t.append(p.cmdline or p.name, style="cyan")
        self.update(t)


class ConfirmKill(ModalScreen[bool]):
    BINDINGS = [
        Binding("y,enter", "yes", "Yes"),
        Binding("n,escape,q", "no", "No"),
    ]
    DEFAULT_CSS = """
    ConfirmKill { align: center middle; background: $background 60%; }
    ConfirmKill > Vertical {
        width: 96; max-height: 85%; height: auto;
        border: round $error; background: $surface; padding: 1 2;
    }
    ConfirmKill .title { text-style: bold; }
    ConfirmKill .tree { height: auto; max-height: 24; overflow-y: auto; margin: 1 0; }
    ConfirmKill .hint { color: $text-muted; }
    ConfirmKill Horizontal { height: auto; margin-top: 1; }
    ConfirmKill .btn { padding: 0 3; margin-right: 2; text-style: bold; }
    ConfirmKill .yes { background: $error; color: $text; }
    ConfirmKill .no { background: $panel; color: $text; }
    """

    def __init__(self, root: Proc, force: bool) -> None:
        super().__init__()
        self.root = root
        self.force = force

    def compose(self) -> ComposeResult:
        kids = descendants(self.root)
        sig = "SIGKILL" if self.force else "SIGTERM → SIGKILL after 3s"
        title = Text()
        title.append("☠  Kill ", style="bold red")
        title.append(self.root.name, style="bold")
        title.append(f" (pid {self.root.pid})", style="dim")
        title.append(f" and {len(kids)} descendant(s)", style="bold")
        title.append(f"   {sig}", style="italic yellow")

        tree = Text()
        tree.append(f"{self.root.pid:>7} ", style="dim")
        tree.append(self.root.name, style="bold red")
        tree.append(f"  {self.root.cmdline[:70]}\n", style="dim")
        lines = list(self._walk(self.root, ""))
        for line in lines[:150]:
            tree.append_text(line)
        if len(lines) > 150:
            tree.append(f"        … {len(lines) - 150} more\n", style="dim")

        with Vertical():
            yield Label(title, classes="title")
            yield Static(tree, classes="tree")
            with Horizontal():
                yield Label(" y  kill ", classes="btn yes")
                yield Label(" n  cancel ", classes="btn no")

    def _walk(self, p: Proc, prefix: str):
        kids = sorted(p.children, key=lambda x: x.pid)
        for i, c in enumerate(kids):
            last = i == len(kids) - 1
            t = Text()
            t.append(f"{c.pid:>7} ", style="dim")
            t.append(prefix + ("└─ " if last else "├─ "), style="red")
            t.append(c.name, style="bold")
            t.append(f"  {c.cmdline[:60]}\n", style="dim")
            yield t
            yield from self._walk(c, prefix + ("   " if last else "│  "))

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class HelpScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q,question_mark", "dismiss", "Close")]
    DEFAULT_CSS = """
    HelpScreen { align: center middle; background: $background 60%; }
    HelpScreen > Vertical { width: 78; height: auto; border: round $primary; background: $surface; padding: 1 2; }
    """
    HELP = """[b magenta]thtop[/b magenta]  — process tree viewer, one key to kill a whole tree

[b]↑ ↓ PgUp PgDn[/b]   move            [b]/[/b]   filter (name, cmd, pid, port)
[b]k[/b]              kill tree (TERM → KILL)   [b]K[/b]   kill tree with -9
[b]c  m  p  n[/b]     sort cpu / mem / pid / name
[b]t[/b]              tree ⇄ flat     [b]u[/b]   my processes ⇄ all
[b]i[/b]              detail panel    [b]space[/b] pause refresh
[b]r[/b]              refresh now     [b]q[/b]   quit
[b]Esc[/b]            clear filter    [b]?[/b]   this help

Kill always targets the selected process [i]and every descendant[/i].
Children are signalled first, then the parent."""

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.HELP)


# ----------------------------------------------------------------------------- app


class ThTop(App):
    TITLE = "thtop"
    CSS = """
    Screen { layout: vertical; }
    #search { display: none; dock: bottom; border: round $primary; }
    #search.visible { display: block; }
    DataTable { height: 1fr; }
    DataTable > .datatable--cursor { background: $primary 35%; text-style: bold; }
    DataTable > .datatable--header { background: $panel; color: $text-muted; text-style: bold; }
    Details.hidden { display: none; }
    """
    BINDINGS = [
        Binding("k", "kill(False)", "Kill tree"),
        Binding("K", "kill(True)", "Kill -9"),
        Binding("slash", "search", "Filter"),
        Binding("escape", "clear_search", "Clear", show=False),
        Binding("c", "sort('cpu')", "CPU"),
        Binding("m", "sort('mem')", "MEM"),
        Binding("p", "sort('pid')", "PID", show=False),
        Binding("n", "sort('name')", "Name", show=False),
        Binding("t", "toggle_tree", "Tree/Flat"),
        Binding("u", "toggle_mine", "Mine/All"),
        Binding("i", "toggle_details", "Info"),
        Binding("space", "toggle_pause", "Pause", show=False),
        Binding("r", "refresh_now", "Refresh", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.procs: dict[int, Proc] = {}
        self.sort_key = "cpu"
        self.tree_mode = True
        self.only_mine = True
        self.paused = False
        self.show_details = True
        self.filter_text = ""
        self.my_user = psutil.Process().username().split("\\")[-1]
        self.show_ports = True

    def compose(self) -> ComposeResult:
        yield Meters()
        yield DataTable(cursor_type="row", zebra_stripes=True)
        yield Details()
        yield Input(placeholder="filter: name, command, pid or port · Enter to keep · Esc to clear", id="search")
        yield Footer()

    def on_mount(self) -> None:
        self.theme = "tokyo-night"
        table = self.query_one(DataTable)
        table.add_column("PID", key="pid", width=7)
        table.add_column("USER", key="user", width=9)
        table.add_column("S", key="st", width=1)
        table.add_column("CPU%", key="cpu", width=BAR_W + 6)
        table.add_column("MEM", key="mem", width=BAR_W + 7)
        table.add_column("AGE", key="age", width=6)
        table.add_column("PORTS", key="ports", width=12)
        table.add_column("NAME · COMMAND", key="name")
        psutil.cpu_percent(None)
        for p in psutil.process_iter():
            try:
                p.cpu_percent(None)
            except psutil.Error:
                pass
        self.refresh_data()
        self.set_interval(REFRESH_SECONDS, self.refresh_data)

    # ---------- data ----------

    @work(exclusive=True, thread=True)
    def refresh_data(self) -> None:
        if self.paused:
            return
        procs = snapshot(self.show_ports)
        self.call_from_thread(self._apply, procs)

    def _apply(self, procs: dict[int, Proc]) -> None:
        self.procs = procs
        self.render_table()

    def _user_ok(self, p: Proc) -> bool:
        return not self.only_mine or p.user == self.my_user

    def _matches(self, p: Proc) -> bool:
        return self._user_ok(p) and self._filter_ok(p)

    def _filter_ok(self, p: Proc) -> bool:
        if not self.filter_text:
            return True
        f = self.filter_text.lower()
        if f.isdigit():
            n = int(f)
            if p.pid == n or n in p.ports:
                return True
        return f in p.name.lower() or f in p.cmdline.lower()

    def _sorter(self):
        if self.sort_key == "cpu":
            return lambda p: -subtree_cpu(p) if self.tree_mode else -p.cpu
        if self.sort_key == "mem":
            return lambda p: -subtree_mem(p) if self.tree_mode else -p.mem_mb
        if self.sort_key == "name":
            return lambda p: p.name.lower()
        return lambda p: p.pid

    def _visible_rows(self) -> list[tuple[Proc, str]]:
        """Return (proc, tree_prefix) rows in display order."""
        key = self._sorter()
        if not self.tree_mode:
            flat = [p for p in self.procs.values() if self._matches(p)]
            return [(p, "") for p in sorted(flat, key=key)]

        rows: list[tuple[Proc, str]] = []

        def logical_children(p: Proc, inherited: bool) -> list[Proc]:
            """Children to show under p. A node that matched the filter shows its whole subtree
            (inherited=True); otherwise non-matching intermediates are collapsed away."""
            out: list[Proc] = []
            for c in p.children:
                if self._user_ok(c) and (inherited or self._filter_ok(c)):
                    out.append(c)
                elif self._user_ok(c) or not inherited:
                    out.extend(logical_children(c, False))
            return out

        def walk(p: Proc, prefix: str, branch: str, inherited: bool) -> None:
            rows.append((p, branch))
            inh = inherited or self._filter_ok(p)
            kids = sorted(logical_children(p, inh), key=key)
            for i, c in enumerate(kids):
                last = i == len(kids) - 1
                walk(c, prefix + ("   " if last else "│  "), prefix + ("└─ " if last else "├─ "), inh)

        real_roots = [p for p in self.procs.values() if p.ppid not in self.procs or p.ppid == p.pid]
        logical_roots: list[Proc] = []
        for r in real_roots:
            logical_roots.extend([r] if self._matches(r) else logical_children(r, False))
        for r in sorted(logical_roots, key=key):
            walk(r, "", "", False)
        return rows

    def render_table(self) -> None:
        table = self.query_one(DataTable)
        cur_pid = self._selected_pid()
        scroll_y = table.scroll_y
        table.clear()
        rows = self._visible_rows()
        cursor_row = 0
        vm_total = psutil.virtual_memory().total / 1048576
        fixed = 7 + 9 + 1 + (BAR_W + 6) + (BAR_W + 7) + 6 + 12 + 8 * 3 + 2
        name_w = max(24, table.size.width - fixed)
        for idx, (p, branch) in enumerate(rows):
            icon, col = STATUS_ICON.get(p.status, ("?", "dim"))
            if p.status == "running" and p.cpu < 0.5:
                icon, col = "●", FAINT
            name = Text()
            name.append(branch, style="dim")
            name.append(p.name, style="bold" if p.children else "")
            if p.cmdline and p.cmdline != p.name:
                room = name_w - len(branch) - len(p.name) - 2
                if room > 8:
                    cmd = p.cmdline if len(p.cmdline) <= room else p.cmdline[: room - 1] + "…"
                    name.append("  " + cmd, style="dim")
            cpu = Text.assemble(bar(p.cpu), f" {p.cpu:5.1f}")
            if p.cpu >= 50:
                cpu.stylize("bold", len(cpu) - 5)
            mem_pct = p.mem_mb / vm_total * 100 if vm_total else 0
            mem = Text.assemble(bar(mem_pct * 4, lo="blue", mid="blue", hi="magenta"), f" {fmt_mem(p.mem_mb):>6}")
            ports = ",".join(str(x) for x in sorted(set(p.ports))[:3])
            table.add_row(
                Text(str(p.pid), justify="right"),
                Text(p.user[:9], style="dim" if p.user != self.my_user else ""),
                Text(icon, style=col),
                cpu,
                mem,
                Text(fmt_age(p.started), style="dim", justify="right"),
                Text(ports, style="bold green"),
                name,
                key=str(p.pid),
            )
            if p.pid == cur_pid:
                cursor_row = idx
        if rows:
            table.move_cursor(row=cursor_row, animate=False)
            table.scroll_y = scroll_y
        self.query_one(Meters).update_meters(self.procs, len(rows), self.paused)
        self._update_details()
        self.sub_title = (
            f"sort {self.sort_key} · {'tree' if self.tree_mode else 'flat'} · "
            f"{'mine' if self.only_mine else 'all'}" + (f" · filter “{self.filter_text}”" if self.filter_text else "")
        )

    def _update_details(self) -> None:
        pid = self._selected_pid()
        self.query_one(Details).show(self.procs.get(pid) if pid is not None else None)

    def on_resize(self) -> None:
        if self.procs:
            self.render_table()

    def on_data_table_row_highlighted(self, _: DataTable.RowHighlighted) -> None:
        self._update_details()

    def _selected_pid(self) -> int | None:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        try:
            key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
            return int(key.value) if key.value is not None else None
        except Exception:
            return None

    # ---------- actions ----------

    def action_kill(self, force: bool) -> None:
        pid = self._selected_pid()
        if pid is None or pid not in self.procs:
            return
        p = self.procs[pid]
        if pid in (os.getpid(), 1):
            self.notify("Refusing to kill that.", severity="warning")
            return

        def done(ok: bool | None) -> None:
            if ok:
                self._do_kill(p, force)

        self.push_screen(ConfirmKill(p, force), done)

    @work(thread=True)
    def _do_kill(self, p: Proc, force: bool) -> None:
        killed, alive, errors, skipped = kill_tree(p.pid, p.started, force)
        msg = f"{p.name} ({p.pid}): killed {killed}, survived {alive}"
        if skipped:
            msg += f", skipped {skipped} (process changed)"
        sev = "information" if alive == 0 and not errors and not skipped else "warning"
        if errors:
            msg += " | " + "; ".join(errors[:3])
        self.call_from_thread(self.notify, msg, severity=sev, timeout=6, title="kill tree")
        time.sleep(0.3)
        self.call_from_thread(self.refresh_data)

    def action_search(self) -> None:
        inp = self.query_one("#search", Input)
        inp.add_class("visible")
        inp.focus()

    def action_clear_search(self) -> None:
        inp = self.query_one("#search", Input)
        inp.value = ""
        inp.remove_class("visible")
        self.filter_text = ""
        self.query_one(DataTable).focus()
        self.render_table()

    def on_input_changed(self, ev: Input.Changed) -> None:
        self.filter_text = ev.value.strip()
        self.render_table()

    def on_input_submitted(self, ev: Input.Submitted) -> None:
        self.query_one(DataTable).focus()

    def action_sort(self, key: str) -> None:
        self.sort_key = key
        self.render_table()

    def action_toggle_tree(self) -> None:
        self.tree_mode = not self.tree_mode
        self.render_table()

    def action_toggle_mine(self) -> None:
        self.only_mine = not self.only_mine
        self.render_table()

    def action_toggle_details(self) -> None:
        self.show_details = not self.show_details
        self.query_one(Details).set_class(not self.show_details, "hidden")

    def action_refresh_now(self) -> None:
        self.refresh_data()

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        self.query_one(Meters).update_meters(self.procs, self.query_one(DataTable).row_count, self.paused)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())


def main() -> None:
    ThTop().run()


if __name__ == "__main__":
    main()
