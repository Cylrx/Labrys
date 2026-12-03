"""Command-line interface for the lab-tensorboard external Labrys subcommand."""

from __future__ import annotations

import argparse
import contextlib
import json
import signal
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Any

from lab_tensorboard import __version__, board, forms, labrys, store, sync, theme
from lab_tensorboard.errors import LabTensorBoardError

DEFAULT_SYNC_DURATION = "8m"


class Parser(argparse.ArgumentParser):
    """Argument parser that raises actionable LabTensorBoardError instead of exiting."""

    def error(self, message: str) -> None:
        raise LabTensorBoardError(message, 2)


def _positive_int(minimum: int, label: str):
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{label} must be an integer.") from None
        if value < minimum:
            raise argparse.ArgumentTypeError(f"{label} must be at least {minimum}.")
        return value

    return parse


def _valid_port(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be an integer.") from None
    if not (1 <= value <= 65535):
        raise argparse.ArgumentTypeError("port must be between 1 and 65535.")
    return value


def _add_shared_args(
    parser: argparse.ArgumentParser,
    *,
    default_duration: str | None,
    suppress_defaults: bool = False,
) -> None:
    parser.add_argument(
        "--cluster",
        dest="clusters",
        action="append",
        default=argparse.SUPPRESS if suppress_defaults else [],
        metavar="ID",
        help="Registered cluster ID to sync (repeatable; defaults to all configured).",
    )
    dur_help = (
        f"Labrys session duration, e.g. 8m, 6h, 2d (default: {default_duration})."
        if default_duration
        else "Labrys session duration, e.g. 6h, 24h, 3d (prompts with history if omitted)."
    )
    parser.add_argument(
        "-d",
        "--duration",
        default=argparse.SUPPRESS if suppress_defaults else default_duration,
        help=dur_help,
    )
    parser.add_argument(
        "--session",
        default=argparse.SUPPRESS if suppress_defaults else None,
        help="Reuse an existing Labrys session ID without closing it on exit.",
    )
    parser.add_argument(
        "--request-auth",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Request authorization via Labrys's separate-terminal approval flow.",
    )
    parser.add_argument(
        "--logdir",
        default=argparse.SUPPRESS if suppress_defaults else None,
        help="Override the local TensorBoard cache directory.",
    )


def _build_parser() -> Parser:
    parser = Parser(
        prog="lab-tensorboard",
        description="Sync remote TensorBoard logs through Labrys and serve TensorBoard locally.",
    )
    _add_shared_args(parser, default_duration=None)
    parser.add_argument(
        "--interval",
        type=_positive_int(5, "interval"),
        default=None,
        help="Remote sync interval in seconds (default: 30).",
    )
    parser.add_argument(
        "--port",
        type=_valid_port,
        default=None,
        help="Local TensorBoard port on 127.0.0.1 (default: 6006).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        default=None,
        help="Skip Labrys and remote sync; view local cached logs only.",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        default=None,
        help="Do not open the browser automatically.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"lab-tensorboard {__version__}")

    sub = parser.add_subparsers(dest="command")

    sync_p = sub.add_parser(
        "sync",
        help="Run one incremental sync without launching TensorBoard.",
    )
    _add_shared_args(sync_p, default_duration=DEFAULT_SYNC_DURATION, suppress_defaults=True)
    sync_p.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")

    cfg_p = sub.add_parser(
        "config",
        help="Show or edit encrypted cluster TensorBoard sources.",
    )
    cfg_p.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    cfg_sub = cfg_p.add_subparsers(dest="action")

    show_p = cfg_sub.add_parser("show", help="Show configured clusters and local cache path.")
    show_p.add_argument(
        "--json", dest="sub_json", action="store_true", help="Emit machine-readable JSON output."
    )

    set_p = cfg_sub.add_parser(
        "set", help="Add or update a cluster source (interactive form if flags omitted)."
    )
    set_p.add_argument("cluster", nargs="?", default=None, help="Registered Labrys cluster ID.")
    set_p.add_argument("--namespace", default=None, help="Kubernetes namespace.")
    set_p.add_argument("--pod", default=None, help="Running Notebook or Pod name.")
    set_p.add_argument(
        "--remote-dir", default=None, help="Absolute remote path to the TensorBoard root."
    )
    set_p.add_argument("--container", default=None, help="Optional container name.")
    set_p.add_argument(
        "--logdir", default=argparse.SUPPRESS, help="Optional default local cache directory."
    )
    set_p.add_argument(
        "--json", dest="sub_json", action="store_true", help="Emit machine-readable JSON output."
    )

    logdir_p = cfg_sub.add_parser(
        "logdir", help="Set the default local TensorBoard cache directory."
    )
    logdir_p.add_argument("path", help="Local directory for synced TensorBoard logs.")
    logdir_p.add_argument(
        "--json", dest="sub_json", action="store_true", help="Emit machine-readable JSON output."
    )

    rm_p = cfg_sub.add_parser("remove", help="Remove a configured cluster.")
    rm_p.add_argument("cluster", help="Configured cluster ID to remove.")
    rm_p.add_argument(
        "--json", dest="sub_json", action="store_true", help="Emit machine-readable JSON output."
    )
    return parser


def _emit_json(
    operation: str,
    status: str,
    *,
    target: dict[str, Any] | None = None,
    data: Any = None,
) -> None:
    print(
        json.dumps(
            {
                "schema_version": 1,
                "operation": operation,
                "status": status,
                "target": target,
                "data": data,
            },
            ensure_ascii=True,
        )
    )


def _select_clusters(
    state: store.State, requested: Sequence[str]
) -> list[tuple[str, store.ClusterTarget]]:
    if not state.clusters:
        raise LabTensorBoardError(
            "No clusters configured yet. Run 'lab-tensorboard config set' to configure one.", 4
        )
    if not requested:
        return [(cid, state.clusters[cid]) for cid in sorted(state.clusters)]
    selected: list[tuple[str, store.ClusterTarget]] = []
    seen: set[str] = set()
    for raw in requested:
        cid = store.validate_cluster_id(raw)
        if cid in seen:
            continue
        if cid not in state.clusters:
            configured = ", ".join(sorted(state.clusters))
            raise LabTensorBoardError(
                f"Cluster '{cid}' is not configured. Configured: {configured}.", 4
            )
        seen.add(cid)
        selected.append((cid, state.clusters[cid]))
    return selected


def _sync_rows(
    results: Sequence[sync.ClusterSyncResult],
) -> list[tuple[str, str, str, str, str, str]]:
    rows: list[tuple[str, str, str, str, str, str]] = []
    for res in results:
        source = f"{res.pod}:{res.remote_dir}"
        if res.error:
            rows.append((res.cluster, source, "—", "—", res.error, "bad"))
        elif res.synced_files > 0:
            rows.append(
                (
                    res.cluster,
                    source,
                    f"{res.synced_files}/{res.total_files}",
                    theme.format_bytes(res.synced_bytes),
                    "synced",
                    "good",
                )
            )
        else:
            rows.append(
                (res.cluster, source, str(res.total_files), "0 B", "up to date", "muted")
            )
    return rows


def _reject_watch_flags(args: argparse.Namespace, command: str) -> None:
    for attr, flag in (
        ("offline", "--offline"),
        ("port", "--port"),
        ("interval", "--interval"),
        ("no_open", "--no-open"),
    ):
        if getattr(args, attr, None) is not None:
            raise LabTensorBoardError(f"{flag} is only supported in watch mode, not '{command}'.", 2)


def _run_config(args: argparse.Namespace) -> bool:
    machine = bool(getattr(args, "json", False) or getattr(args, "sub_json", False))
    action = args.action or "show"
    _reject_watch_flags(args, f"config {action}")
    for attr, flag in (
        ("clusters", "--cluster"),
        ("duration", "--duration"),
        ("session", "--session"),
        ("request_auth", "--request-auth"),
    ):
        val = getattr(args, attr, None)
        if val:
            raise LabTensorBoardError(f"{flag} is not valid with 'config {action}'.", 2)
    if action != "set" and getattr(args, "logdir", None) is not None:
        raise LabTensorBoardError(
            f"--logdir is not valid with 'config {action}'; use 'config logdir <path>'.", 2
        )

    if action == "show":
        state = store.load_state()
        file_path = store.state_path()
        data = {**state.public_dict(), "state_path": str(file_path)}
        if machine:
            _emit_json("tensorboard.config.show", "ok", data=data)
            return machine
        theme.heading("TensorBoard config", str(file_path))
        theme.details([("Local cache", str(state.logdir)), ("Clusters", str(len(state.clusters)))])
        if state.clusters:
            theme.config_table(
                [
                    (
                        cid,
                        t.namespace,
                        f"{t.pod}/{t.container}" if t.container else t.pod,
                        t.remote_dir,
                    )
                    for cid, t in sorted(state.clusters.items())
                ]
            )
        else:
            theme.note("No clusters configured yet. Run 'lab-tensorboard config set' to add one.")
        return machine

    if action == "set":
        has_all_flags = all(
            v is not None for v in (args.cluster, args.namespace, args.pod, args.remote_dir)
        )
        has_any_flag = any(
            v is not None for v in (args.namespace, args.pod, args.remote_dir, args.container)
        )
        if not has_all_flags:
            if machine or has_any_flag:
                raise LabTensorBoardError(
                    "Supply <cluster>, --namespace, --pod, and --remote-dir together, "
                    "or run 'lab-tensorboard config set' interactively without flags.",
                    2,
                )
            state = store.load_state()
            cid, target = forms.prompt_cluster_config(state, initial_cluster=args.cluster)
        else:
            cid = store.validate_cluster_id(args.cluster)
            target = store.ClusterTarget(
                namespace=store.validate_namespace(args.namespace),
                pod=store.validate_pod(args.pod),
                remote_dir=store.validate_remote_dir(args.remote_dir),
                container=(
                    store.validate_container(args.container)
                    if args.container is not None
                    else None
                ),
            )

        logdir = store.validate_logdir(args.logdir) if args.logdir is not None else None
        updated = store.set_cluster(cid, target, logdir=logdir)
        if machine:
            _emit_json(
                "tensorboard.config.set",
                "ok",
                target={"cluster": cid},
                data={**updated.public_dict(), "state_path": str(store.state_path())},
            )
            return machine
        theme.heading("TensorBoard config", str(store.state_path()))
        theme.success(f"Saved cluster {cid}", f"{target.pod}  →  {target.remote_dir}")
        detail_rows = [
            ("Cluster", cid),
            ("Namespace", target.namespace),
            ("Pod", target.pod),
        ]
        if target.container is not None:
            detail_rows.append(("Container", target.container))
        detail_rows.extend(
            [
                ("Remote path", target.remote_dir),
                ("Local cache", str(updated.logdir)),
            ]
        )
        theme.details(detail_rows)
        return machine

    if action == "logdir":
        logdir = store.validate_logdir(args.path)
        updated = store.set_logdir(logdir)
        if machine:
            _emit_json(
                "tensorboard.config.logdir",
                "ok",
                data={**updated.public_dict(), "state_path": str(store.state_path())},
            )
            return machine
        theme.heading("TensorBoard config", str(store.state_path()))
        theme.success("Updated local cache", str(updated.logdir))
        return machine

    if action == "remove":
        cid = store.validate_cluster_id(args.cluster)
        updated = store.remove_cluster(cid)
        if machine:
            _emit_json(
                "tensorboard.config.remove",
                "ok",
                target={"cluster": cid},
                data={**updated.public_dict(), "state_path": str(store.state_path())},
            )
            return machine
        theme.heading("TensorBoard config", str(store.state_path()))
        theme.success(f"Removed cluster {cid}")
        return machine

    raise LabTensorBoardError(f"Unknown config action: {action}", 2)


def _run_sync(args: argparse.Namespace) -> bool:
    machine = bool(args.json)
    _reject_watch_flags(args, "sync")
    raw_duration = args.duration if args.duration is not None else DEFAULT_SYNC_DURATION
    duration = store.validate_duration(raw_duration)
    state = store.load_state()
    selected = _select_clusters(state, args.clusters)
    logdir = store.validate_logdir(args.logdir) if args.logdir is not None else state.logdir
    cluster_ids = [cid for cid, _ in selected]

    if not machine:
        theme.heading("TensorBoard sync", " · ".join(cluster_ids))

    with labrys.LabSession(
        session_id=args.session,
        duration=duration,
        clusters=cluster_ids,
        request_auth=args.request_auth,
    ) as session:
        with _stop_signal_scope() as stop_flag:
            stop_check = lambda: stop_flag[0]
            try:
                results = sync.sync_all_clusters(
                    session.session_id, selected, logdir, stop_requested=stop_check
                )
            except LabTensorBoardError as exc:
                if stop_flag[0] or exc.code == 130:
                    raise LabTensorBoardError("Cancelled.", 130) from None
                raise
            if stop_flag[0]:
                raise LabTensorBoardError("Cancelled.", 130)

    had_errors = any(res.error is not None for res in results)
    total_synced = sum(res.synced_files for res in results)
    total_bytes = sum(res.synced_bytes for res in results)
    payload = {
        "logdir": str(logdir),
        "synced_files": total_synced,
        "synced_bytes": total_bytes,
        "clusters": [res.to_dict() for res in results],
    }

    if machine:
        _emit_json("tensorboard.sync", "partial" if had_errors else "ok", data=payload)
        if had_errors:
            raise SystemExit(4)
        return machine

    theme.sync_table(_sync_rows(results))
    if had_errors:
        raise LabTensorBoardError("One or more clusters failed to sync.", 4)
    if total_synced > 0:
        theme.success(
            f"Synced {total_synced} file{'s' if total_synced != 1 else ''}",
            theme.format_bytes(total_bytes),
        )
    else:
        theme.success("Local cache is up to date", str(logdir))
    return machine


@contextlib.contextmanager
def _stop_signal_scope() -> Iterator[list[bool]]:
    stop_flag = [False]
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)

    def handle_stop(signum: int, frame: Any) -> None:
        stop_flag[0] = True

    previous = {sig: signal.getsignal(sig) for sig in signals}
    try:
        for sig in signals:
            signal.signal(sig, handle_stop)
        yield stop_flag
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _run_watch(args: argparse.Namespace) -> bool:
    port = args.port if args.port is not None else 6006
    interval = args.interval if args.interval is not None else 30
    offline = bool(args.offline)
    no_open = bool(args.no_open)

    board.ensure_port_available("127.0.0.1", port)
    state = store.load_state()
    logdir = store.validate_logdir(args.logdir) if args.logdir is not None else state.logdir

    if offline:
        explicit_clusters = [store.validate_cluster_id(c) for c in args.clusters]
        selected_ids = explicit_clusters or sorted(state.clusters)
        tb_args, display_target = board.resolve_board_target(
            logdir,
            selected_ids,
            filter_clusters=bool(explicit_clusters),
            require_existing=True,
        )
        theme.heading("TensorBoard", f"offline · 127.0.0.1:{port}")
        with _stop_signal_scope() as stop_flag:
            stop_check = lambda: stop_flag[0]
            with board.TensorBoardServer(
                tb_args, port=port, stop_requested=stop_check
            ) as server:
                if stop_flag[0]:
                    raise SystemExit(130)
                theme.success("TensorBoard ready", server.url)
                theme.details(
                    [
                        ("Board", server.url),
                        ("Logs", display_target),
                        ("Mode", "offline  ·  Ctrl+C to stop"),
                    ]
                )
                if not no_open:
                    server.open_browser()
                while not stop_flag[0]:
                    if not server.is_alive():
                        raise LabTensorBoardError("TensorBoard exited unexpectedly.", 4)
                    time.sleep(0.5)
        theme.note("TensorBoard stopped.", stderr=True)
        raise SystemExit(130)

    # First-run interactive onboarding if no clusters are configured yet.
    if not state.clusters and sys.stdin.isatty() and sys.stdout.isatty():
        cid, target = forms.prompt_cluster_config(state)
        state = store.set_cluster(cid, target)

    selected = _select_clusters(state, args.clusters)
    cluster_ids = [cid for cid, _ in selected]

    duration = args.duration
    if args.session is None:
        if duration is None:
            if sys.stdin.isatty() and sys.stdout.isatty():
                duration = forms.prompt_duration(state)
            else:
                raise LabTensorBoardError(
                    "Supply --duration (e.g. --duration 24h) in non-interactive mode.", 2
                )
        else:
            duration = store.validate_duration(duration)
        store.record_duration(duration)

    theme.heading(
        "TensorBoard",
        f"{' · '.join(cluster_ids)} · every {interval}s · 127.0.0.1:{port}",
    )

    lab_session = labrys.LabSession(
        session_id=args.session,
        duration=duration or "24h",
        clusters=cluster_ids,
        request_auth=args.request_auth,
    )
    user_stopped = [False]
    try:
        with lab_session as session:
            with _stop_signal_scope() as stop_flag:
                def stop_check() -> bool:
                    if stop_flag[0]:
                        user_stopped[0] = True
                    return stop_flag[0]

                try:
                    initial_results = sync.sync_all_clusters(
                        session.session_id, selected, logdir, stop_requested=stop_check
                    )
                except LabTensorBoardError as exc:
                    if stop_check() or exc.code == 130:
                        user_stopped[0] = True
                        raise SystemExit(130) from None
                    raise
                if stop_check():
                    raise SystemExit(130)
                theme.sync_table(_sync_rows(initial_results))

                tb_args, display_target = board.resolve_board_target(
                    logdir,
                    cluster_ids,
                    filter_clusters=bool(args.clusters),
                    require_existing=False,
                )
                session_label = (
                    f"expires in {theme.format_duration(session.expires_in)}"
                    if session.expires_in is not None
                    else "external"
                )
                failed_errors = {res.cluster: res.error for res in initial_results if res.error}

                with board.TensorBoardServer(
                    tb_args, port=port, stop_requested=stop_check
                ) as server:
                    if stop_check():
                        raise SystemExit(130)
                    theme.success("TensorBoard ready", server.url)
                    theme.details(
                        [
                            ("Board", server.url),
                            ("Logs", display_target),
                            ("Session", session_label),
                            ("Sync", f"every {interval}s  ·  Ctrl+C to stop"),
                        ]
                    )
                    if not no_open:
                        server.open_browser()

                    next_sync = time.monotonic() + interval
                    while not stop_check():
                        if not server.is_alive():
                            raise LabTensorBoardError("TensorBoard exited unexpectedly.", 4)
                        if session.owned and not lab_session.is_alive():
                            if stop_check():
                                break
                            raise LabTensorBoardError(
                                "The Labrys authorization session has ended. "
                                "Local cache remains viewable via 'lab-tensorboard --offline'.",
                                3,
                            )
                        if time.monotonic() < next_sync:
                            time.sleep(0.5)
                            continue

                        try:
                            tick_results = sync.sync_all_clusters(
                                session.session_id, selected, logdir, stop_requested=stop_check
                            )
                        except LabTensorBoardError as exc:
                            if stop_check() or exc.code == 130:
                                break
                            raise
                        if stop_check():
                            break
                        stamp = datetime.now().strftime("%H:%M:%S")
                        synced_files = sum(res.synced_files for res in tick_results)
                        synced_bytes = sum(res.synced_bytes for res in tick_results)
                        for res in tick_results:
                            if res.error:
                                if failed_errors.get(res.cluster) != res.error:
                                    theme.error(f"{res.cluster}: {res.error}  ({stamp})")
                                    failed_errors[res.cluster] = res.error
                            elif res.cluster in failed_errors:
                                theme.success(f"Recovered {res.cluster}", stamp)
                                failed_errors.pop(res.cluster, None)
                        if synced_files > 0:
                            theme.success(
                                f"Synced {synced_files} file{'s' if synced_files != 1 else ''}",
                                f"{theme.format_bytes(synced_bytes)}  ·  {stamp}",
                            )
                        next_sync = time.monotonic() + interval
    except LabTensorBoardError as exc:
        if exc.code == 3 and not user_stopped[0]:
            board.notify_desktop(
                "lab-tensorboard",
                "Labrys authorization ended. TensorBoard stopped.",
            )
        raise

    theme.note("TensorBoard stopped.", stderr=True)
    raise SystemExit(130)


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point for the `lab-tensorboard` command."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    machine = "--json" in raw_args
    try:
        parsed = _build_parser().parse_args(raw_args)
        if parsed.command == "sync":
            machine = _run_sync(parsed)
        elif parsed.command == "config":
            machine = _run_config(parsed)
        else:
            machine = _run_watch(parsed)
    except LabTensorBoardError as exc:
        if machine:
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "error",
                        "error": str(exc),
                        "code": exc.code,
                        "target": exc.target,
                        "data": exc.data,
                    },
                    ensure_ascii=True,
                )
            )
        else:
            theme.error(str(exc))
        raise SystemExit(exc.code) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as exc:
        message = f"lab-tensorboard failed unexpectedly ({type(exc).__name__}): {exc}"
        if machine:
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "status": "error",
                        "error": message,
                        "code": 8,
                        "target": None,
                        "data": None,
                    },
                    ensure_ascii=True,
                )
            )
        else:
            theme.error(message)
        raise SystemExit(8) from None


if __name__ == "__main__":
    main()
