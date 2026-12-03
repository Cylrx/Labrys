"""Terminal presentation matching Labrys's visual language."""

from __future__ import annotations

from collections.abc import Sequence

from rich import box
from rich.console import Console
from rich.padding import Padding
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

THEME = Theme({"accent": "cyan bold", "muted": "dim", "good": "green", "bad": "red"})
_CONTROL_ESCAPES = {
    code: f"\\x{code:02x}" for code in (*range(32), *range(127, 160)) if chr(code) not in "\n\t"
}


def safe_text(value: str, style: str = "") -> Text:
    """Escape control characters before Rich measures or prints text."""
    return Text(value.translate(_CONTROL_ESCAPES), style=style)


def console(*, stderr: bool = False) -> Console:
    """Return a non-recording Rich console using the Labrys theme."""
    return Console(stderr=stderr, theme=THEME, record=False, markup=False, highlight=False)


def format_bytes(size: int) -> str:
    """Format a byte count using compact binary units."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KiB", "MiB", "GiB"):
        value /= 1024.0
        if value < 1024.0 or unit == "GiB":
            return f"{value:.1f} {unit}"
    return f"{size} B"


def format_duration(seconds: float) -> str:
    """Format a duration in compact human units."""
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, rem = divmod(total, 60)
        return f"{minutes}m" if rem == 0 else f"{minutes}m {rem}s"
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"{hours}h" if minutes == 0 else f"{hours}h {minutes}m"


def heading(
    title: str,
    description: str = "",
    step: str | None = None,
    *,
    stderr: bool = False,
    out: Console | None = None,
) -> None:
    """Print the Labrys brand header."""
    screen = out or console(stderr=stderr)
    screen.print()
    brand = Text.assemble(("◆ lab", "accent"), ("  /  ", "muted"), safe_text(title, "bold"))
    if step:
        brand.append(safe_text(f"    {step}", "muted"))
    screen.print(brand)
    if description:
        screen.print(Padding(safe_text(description, "muted"), (0, 0, 0, 2)))
    screen.print()


def note(message: str, *, stderr: bool = False, out: Console | None = None) -> None:
    """Print a muted informational line."""
    (out or console(stderr=stderr)).print(safe_text(message, "muted"))


def success(
    message: str,
    detail: str = "",
    *,
    stderr: bool = False,
    out: Console | None = None,
) -> None:
    """Print a Labrys success line with optional muted trailing detail."""
    parts: list[tuple[str, str] | Text] = [("✓ ", "good"), safe_text(message, "bold")]
    if detail:
        parts.append(safe_text(f"  {detail}", "muted"))
    (out or console(stderr=stderr)).print(Text.assemble(*parts))


def error(message: str, *, out: Console | None = None) -> None:
    """Print a Labrys error line to stderr."""
    (out or console(stderr=True)).print(Text.assemble(("✕ ", "bad"), safe_text(message)))


def details(
    rows: Sequence[tuple[str, str]],
    title: str | None = None,
    *,
    stderr: bool = False,
    out: Console | None = None,
) -> None:
    """Print an indented two-column key-value grid."""
    table = Table.grid(padding=(0, 3))
    table.add_column(style="muted", no_wrap=True)
    table.add_column(overflow="fold")
    for name, value in rows:
        table.add_row(safe_text(name), safe_text(value))
    screen = out or console(stderr=stderr)
    if title:
        screen.print(safe_text(title, "bold"))
    screen.print(Padding(table, (0, 0, 1, 2)))


def sync_table(
    rows: Sequence[tuple[str, str, str, str, str, str]],
    *,
    out: Console | None = None,
) -> None:
    """Print a compact summary table for synced clusters.

    Each row is (cluster, source, files, size, status_text, status_style).
    """
    table = Table(box=box.SIMPLE, show_edge=False, padding=(0, 1))
    table.add_column("Cluster", style="bold", overflow="fold")
    table.add_column("Source", style="muted", overflow="fold")
    table.add_column("Files", justify="right")
    table.add_column("Size", justify="right")
    table.add_column("Status")
    for cluster, source, files, size, status_text, status_style in rows:
        table.add_row(
            safe_text(cluster),
            safe_text(source),
            safe_text(files),
            safe_text(size),
            safe_text(status_text, status_style),
        )
    (out or console()).print(table)


def config_table(
    rows: Sequence[tuple[str, str, str, str]],
    *,
    out: Console | None = None,
) -> None:
    """Print configured cluster TensorBoard sources."""
    table = Table(box=box.SIMPLE, show_edge=False, padding=(0, 1))
    table.add_column("Cluster", style="bold", overflow="fold")
    table.add_column("Namespace")
    table.add_column("Pod", overflow="fold")
    table.add_column("Remote path", style="muted", overflow="fold")
    for cluster, namespace, pod, remote_dir in rows:
        table.add_row(
            safe_text(cluster),
            safe_text(namespace),
            safe_text(pod),
            safe_text(remote_dir),
        )
    (out or console()).print(table)
