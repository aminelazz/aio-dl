"""Rich & Typer CLI for aio-dl supporting standalone downloads, file selection, and JSON-RPC daemon control."""

from __future__ import annotations

import asyncio
from typing import Optional

import typer
from rich.console import Console
from rich.live import Live
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.prompt import Prompt
from rich.table import Table

from aio_dl.manager import DownloadManager
from aio_dl.models import DownloadOptions, DownloadStatus, DownloadTask, SelectableFile, SourceType
from aio_dl.rpc.client import JsonRpcClient
from aio_dl.rpc.server import JsonRpcServer

app = typer.Typer(
    name="aio-dl",
    help="Universal async downloader for HTTP, Torrents, YouTube, Drive, Mega, Gofile, Buzzheavier & more.",
    no_args_is_help=True,
)
rpc_app = typer.Typer(help="Control a running aio-dl JSON-RPC 2.0 daemon.")
app.add_typer(rpc_app, name="rpc")

console = Console()


def _format_size(num: Optional[int]) -> str:
    if num is None:
        return "-"
    val = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} PiB"


def _render_files_table(files: list[SelectableFile], title: str = "Inspectable Files") -> Table:
    table = Table(title=title, show_lines=False)
    table.add_column("#", justify="right", style="cyan", no_wrap=True)
    table.add_column("Selected", justify="center")
    table.add_column("Path / Name", style="white")
    table.add_column("Size", justify="right", style="green")
    for f in files:
        mark = "[green]yes[/green]" if f.selected else "[dim]no[/dim]"
        table.add_row(str(f.index), mark, f.path or f.name, _format_size(f.size_bytes))
    return table


def _interactive_select(files: list[SelectableFile]) -> tuple[Optional[str], Optional[str]]:
    console.print(_render_files_table(files, title="Select Files to Download"))
    answer = Prompt.ask(
        "Enter indices/ranges (e.g. 1,3-5), glob pattern (e.g. *.mkv), or 'all'",
        default="all",
    ).strip()
    if not answer or answer.lower() == "all":
        return None, None
    if any(ch in answer for ch in ("*", "?", "[")):
        return None, answer
    return answer, None


@app.command("download")
def download_cmd(
    targets: list[str] = typer.Argument(..., help="URLs, magnet links, or .torrent file paths"),
    output_dir: str = typer.Option("./downloads", "-o", "--output-dir", help="Destination directory"),
    filename: Optional[str] = typer.Option(None, "-n", "--filename", help="Override output filename"),
    connections: int = typer.Option(8, "-c", "--connections", help="HTTP connections per file"),
    engine: Optional[SourceType] = typer.Option(None, "--engine", help="Force specific engine"),
    fmt: str = typer.Option("bestvideo+bestaudio/best", "--format", help="yt-dlp format selector"),
    password: Optional[str] = typer.Option(None, "--password", help="Password for protected links"),
    select_files: Optional[str] = typer.Option(None, "--select-files", help="1-based file indices (e.g. 1,3-5)"),
    include: Optional[str] = typer.Option(None, "--include", help="Glob include filter (e.g. *.mkv,*.mp4)"),
    exclude: Optional[str] = typer.Option(None, "--exclude", help="Glob exclude filter (e.g. *.txt,*.nfo)"),
    select: bool = typer.Option(False, "-S", "--select", help="Interactively pick files before downloading"),
    rpc: bool = typer.Option(False, "--rpc", help="Send task(s) to running JSON-RPC daemon"),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url", help="Daemon base URL"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret", help="Daemon secret token"),
) -> None:
    """Download one or more targets asynchronously."""

    async def _run() -> None:
        base_opts = DownloadOptions(
            output_dir=output_dir,
            filename=filename,
            connections=connections,
            engine_override=engine,
            format_selector=fmt,
            password=password,
            select_files=select_files,
            include_pattern=include,
            exclude_pattern=exclude,
        )

        if rpc:
            async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
                for target in targets:
                    opts_dict = base_opts.model_dump(mode="json")
                    if select:
                        files_raw = await client.inspect(target, **opts_dict)
                        files = [SelectableFile.model_validate(f) for f in files_raw]
                        sel_idx, sel_inc = _interactive_select(files)
                        if sel_idx:
                            opts_dict["select_files"] = sel_idx
                        if sel_inc:
                            opts_dict["include_pattern"] = sel_inc
                    res = await client.add(target, **opts_dict)
                    console.print(f"[green]Queued[/green] {res['task_id']} -> {res['url']}")
            return

        async with DownloadManager() as manager:
            if select:
                per_target_opts: list[DownloadOptions] = []
                for target in targets:
                    files = await manager.inspect(target, base_opts)
                    opts_copy = base_opts.model_copy(deep=True)
                    if len(files) > 1:
                        sel_idx, sel_inc = _interactive_select(files)
                        if sel_idx:
                            opts_copy.select_files = sel_idx
                        if sel_inc:
                            opts_copy.include_pattern = sel_inc
                    per_target_opts.append(opts_copy)
            else:
                per_target_opts = [base_opts.model_copy(deep=True) for _ in targets]

            progress = Progress(
                SpinnerColumn(),
                TextColumn("[bold blue][{task.fields[source]}][/bold blue]"),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
                console=console,
            )
            rich_ids: dict[str, TaskID] = {}

            async def _on_event(event: str, task: DownloadTask) -> None:
                rid = rich_ids.get(task.task_id)
                if rid is None:
                    rid = progress.add_task(
                        task.name or task.url,
                        total=task.total_bytes or 100,
                        source=task.source_type.value.upper(),
                    )
                    rich_ids[task.task_id] = rid
                progress.update(
                    rid,
                    description=task.name or task.url,
                    total=task.total_bytes if task.total_bytes else 100,
                    completed=task.downloaded_bytes if task.total_bytes else (
                        100 if task.status == DownloadStatus.COMPLETED else 0
                    ),
                )

            manager.events.subscribe_all(_on_event)

            with progress:
                for target, opts in zip(targets, per_target_opts):
                    await manager.add(target, opts)
                results = await manager.wait_all()

            for t in results:
                if t.status == DownloadStatus.COMPLETED:
                    console.print(f"[green]Completed:[/green] {t.output_path}")
                else:
                    console.print(f"[red]{t.status.value}:[/red] {t.url} ({t.error})")

    asyncio.run(_run())


@app.command("inspect")
def inspect_cmd(
    target: str = typer.Argument(..., help="Target URL, magnet, or .torrent file"),
    password: Optional[str] = typer.Option(None, "--password", help="Optional password"),
    include: Optional[str] = typer.Option(None, "--include", help="Preview glob include filter"),
    exclude: Optional[str] = typer.Option(None, "--exclude", help="Preview glob exclude filter"),
    select_files: Optional[str] = typer.Option(None, "--select-files", help="Preview index selection"),
) -> None:
    """Inspect files inside a torrent, cloud folder, release, list, or playlist."""

    async def _run() -> None:
        opts = DownloadOptions(
            password=password,
            include_pattern=include,
            exclude_pattern=exclude,
            select_files=select_files,
        )
        async with DownloadManager() as manager:
            files = await manager.inspect(target, opts)
        console.print(_render_files_table(files, title=f"Files in {target}"))

    asyncio.run(_run())


@app.command("serve")
def serve_cmd(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address"),
    port: int = typer.Option(6801, "--port", help="Listen port"),
    secret: Optional[str] = typer.Option(None, "--rpc-secret", help="Bearer/query secret token"),
    max_concurrent: int = typer.Option(5, "--max-concurrent", help="Max concurrent downloads"),
    session_file: Optional[str] = typer.Option(None, "--session-file", help="Persist session JSON path"),
) -> None:
    """Start the aio-dl JSON-RPC 2.0 HTTP + WebSocket daemon."""

    async def _run() -> None:
        manager = DownloadManager(
            max_concurrent=max_concurrent,
            session_path=session_file,
            persist_session=bool(session_file),
        )
        server = JsonRpcServer(manager, host=host, port=port, secret=secret)
        console.print(
            f"[bold green]aio-dl JSON-RPC 2.0 server listening on[/bold green] "
            f"http://{host}:{port}/jsonrpc (WS: ws://{host}:{port}/ws)"
        )
        await server.serve_forever()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Daemon stopped.[/yellow]")


@rpc_app.command("add")
def rpc_add(
    target: str = typer.Argument(...),
    output_dir: str = typer.Option("./downloads", "-o", "--output-dir"),
    select_files: Optional[str] = typer.Option(None, "--select-files"),
    include: Optional[str] = typer.Option(None, "--include"),
    exclude: Optional[str] = typer.Option(None, "--exclude"),
    pause_for_selection: bool = typer.Option(False, "--pause-for-selection"),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Add a download to the running JSON-RPC daemon."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            res = await client.add(
                target,
                output_dir=output_dir,
                select_files=select_files,
                include_pattern=include,
                exclude_pattern=exclude,
                pause_for_selection=pause_for_selection,
            )
        console.print(res)

    asyncio.run(_run())


@rpc_app.command("inspect")
def rpc_inspect(
    target: str = typer.Argument(...),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Inspect a target via the JSON-RPC daemon."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            raw_files = await client.inspect(target)
        files = [SelectableFile.model_validate(f) for f in raw_files]
        console.print(_render_files_table(files, title=f"Remote Inspect: {target}"))

    asyncio.run(_run())


@rpc_app.command("files")
def rpc_files(
    task_id: str = typer.Argument(...),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """List files belonging to a daemon task."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            raw_files = await client.get_files(task_id)
        files = [SelectableFile.model_validate(f) for f in raw_files]
        console.print(_render_files_table(files, title=f"Files for task {task_id}"))

    asyncio.run(_run())


@rpc_app.command("select")
def rpc_select(
    task_id: str = typer.Argument(...),
    select_files: Optional[str] = typer.Option(None, "--select-files"),
    include: Optional[str] = typer.Option(None, "--include"),
    exclude: Optional[str] = typer.Option(None, "--exclude"),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Select files for a task on the JSON-RPC daemon and resume if waiting."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            res = await client.select_files(
                task_id,
                select_files=select_files,
                include_pattern=include,
                exclude_pattern=exclude,
            )
        console.print(f"[green]Updated selection for[/green] {res['task_id']} ({res['status']})")

    asyncio.run(_run())


@rpc_app.command("list")
def rpc_list(
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """List all tasks on the JSON-RPC daemon."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            tasks = await client.list()
        table = Table(title="Daemon Tasks")
        table.add_column("ID", style="cyan")
        table.add_column("Engine")
        table.add_column("Status")
        table.add_column("Progress", justify="right")
        table.add_column("Name")
        for t in tasks:
            table.add_row(
                t["task_id"],
                t["source_type"],
                t["status"],
                f"{t.get('progress_pct', 0):.1f}%",
                t.get("name") or t["url"],
            )
        console.print(table)

    asyncio.run(_run())


@rpc_app.command("status")
def rpc_status(
    task_id: str = typer.Argument(...),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Show detailed status of a daemon task."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            console.print(await client.status(task_id))

    asyncio.run(_run())


@rpc_app.command("pause")
def rpc_pause(
    task_id: str = typer.Argument(...),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Pause a task on the daemon."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            console.print(await client.pause(task_id))

    asyncio.run(_run())


@rpc_app.command("resume")
def rpc_resume(
    task_id: str = typer.Argument(...),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Resume a task on the daemon."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            console.print(await client.resume(task_id))

    asyncio.run(_run())


@rpc_app.command("cancel")
def rpc_cancel(
    task_id: str = typer.Argument(...),
    delete_files: bool = typer.Option(False, "--delete-files"),
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Cancel a task on the daemon."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            console.print(await client.cancel(task_id, delete_files=delete_files))

    asyncio.run(_run())


@rpc_app.command("stats")
def rpc_stats(
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Show global daemon download statistics."""

    async def _run() -> None:
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            console.print(await client.stats())

    asyncio.run(_run())


@rpc_app.command("watch")
def rpc_watch(
    rpc_url: str = typer.Option("http://127.0.0.1:6801", "--rpc-url"),
    rpc_secret: Optional[str] = typer.Option(None, "--rpc-secret"),
) -> None:
    """Stream live WebSocket progress updates from the JSON-RPC daemon."""

    async def _run() -> None:
        tasks_map: dict[str, dict] = {}
        async with JsonRpcClient(rpc_url, secret=rpc_secret) as client:
            for item in await client.list():
                tasks_map[item["task_id"]] = item

            def _build_table() -> Table:
                tbl = Table(title="aio-dl Live Watch")
                tbl.add_column("ID", style="cyan")
                tbl.add_column("Engine")
                tbl.add_column("Status")
                tbl.add_column("Progress", justify="right")
                tbl.add_column("Speed", justify="right")
                tbl.add_column("Name")
                for t in tasks_map.values():
                    spd = f"{_format_size(int(t.get('speed_bps', 0)))}/s"
                    tbl.add_row(
                        t["task_id"],
                        t["source_type"],
                        t["status"],
                        f"{t.get('progress_pct', 0):.1f}%",
                        spd,
                        t.get("name") or t["url"],
                    )
                return tbl

            with Live(_build_table(), console=console, refresh_per_second=4) as live:
                async for notif in client.subscribe_events():
                    task_data = notif.get("params", {}).get("task")
                    if isinstance(task_data, dict) and "task_id" in task_data:
                        tasks_map[task_data["task_id"]] = task_data
                        live.update(_build_table())

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass
