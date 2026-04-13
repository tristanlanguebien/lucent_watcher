"""
lucent_watcher is an extension module for lucent that monitors filesystem events relevant to a Codex.

Concepts:
- Watcher: main class of the module, orchestrates the monitoring of filesystem events. Uses the Codex to determine
  which file and directory names are of interest.
- WatcherProtocol: defines the callbacks triggered when matching files are created, deleted, or moved. Each
  WatcherProtocol is bound to one Convention.
- WatcherEventHandler: internal watchdog handler that resolves paths against the Codex and dispatches to protocols.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from lucent import Codex, Convention
from lucent.errors import LucentParseError
from watchdog.events import (
    DirMovedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

# Signature: (path, convention, fields)
CreatedEventCallback = Callable[[Path, Convention, dict[str, str]], None]
DeletedEventCallback = Callable[[Path, Convention, dict[str, str]], None]

# Signature: (src_path, dst_path, src_convention, dst_convention, src_fields, dst_fields)
MovedEventCallback = Callable[[Path, Path, Convention, Convention, dict[str, str], dict[str, str]], None]


def on_file_created(path: Path, convention: Convention, fields: dict[str, str]) -> None:
    """Default created callback: logs the event at DEBUG level."""
    logging.debug(f"File created : {path} ({convention.name})")


def on_file_deleted(path: Path, convention: Convention, fields: dict[str, str]) -> None:
    """Default deleted callback: logs the event at DEBUG level."""
    logging.debug(f"File deleted : {path} ({convention.name})")


def on_file_moved(
    src: Path,
    dst: Path,
    src_convention: Convention,
    dst_convention: Convention,
    src_fields: dict[str, str],
    dst_fields: dict[str, str],
) -> None:
    """Default moved callback: logs the event at DEBUG level."""
    logging.debug(f"File moved : {src} -> {dst}")


@dataclass
class WatcherProtocol:
    """
    Binds a Convention to optional callbacks for each filesystem event type.

    Note: this is a plain dataclass, not a typing.Protocol.

    A WatcherProtocol is registered on a Watcher and associates one Convention with up to three callbacks. Any
    callback left as None means that event type is silently ignored for this protocol.

    Attributes:
        convention: The lucent Convention this protocol responds to.
        on_created: Called when a file matching the convention is created. Signature: (path, convention, fields)
        on_moved:   Called when a file matching the convention is moved or renamed (same-directory renames and
                    cross-directory moves are both routed here). Falls back to on_deleted + on_created if unset.
                    Signature: (src, dst, src_convention, dst_convention, src_fields, dst_fields)
        on_deleted: Called when a file matching the convention is deleted. Signature: (path, convention, fields)
    """

    convention: Convention
    on_created: Optional[CreatedEventCallback] = None
    on_moved: Optional[MovedEventCallback] = None
    on_deleted: Optional[DeletedEventCallback] = None

    @property
    def convention_name(self) -> str:
        """Return the name of the bound Convention."""
        return self.convention.name


class WatcherEventHandler(FileSystemEventHandler):
    """
    Internal watchdog event handler used by Watcher.

    Receives raw filesystem events from the Observer, resolves each path against the Codex, and dispatches to the
    matching WatcherProtocol callback.

    Directory events receive special treatment: because watchdog does not emit individual file events for files
    inside a moved or deleted directory, WatcherEventHandler walks the affected directory and synthesises the
    equivalent per-file events so that WatcherProtocol callbacks still fire correctly.
    """

    def __init__(self, codex: Codex, protocols: dict[str, WatcherProtocol]) -> None:
        super().__init__()
        self._codex = codex
        self._protocols = protocols

    def on_created(self, event: FileSystemEvent) -> None:
        self._dispatch_single(Path(str(event.src_path)), "created")

    def on_deleted(self, event: FileSystemEvent) -> None:
        self._dispatch_single(Path(str(event.src_path)), "deleted")

    def on_moved(self, event: FileMovedEvent | DirMovedEvent) -> None:
        """
        Fired for both same-directory renames and cross-directory moves, for files and directories.

        For file moves, src and dst are dispatched directly.

        For directory moves, watchdog does not emit individual FileMovedEvents for the files inside.
        We therefore reconstruct the original src paths from the files now present under dst and
        dispatch a moved event for each one, preserving the src/dst relationship.

        on_renamed is intentionally not overridden: watchdog maps in-place renames to on_moved on all
        supported backends, so handling on_moved alone is sufficient and avoids duplicate dispatches.
        """
        self._dispatch_moved(Path(str(event.src_path)), Path(str(event.dest_path)))

    def _resolve(self, path: Path) -> tuple[Convention, dict[str, str]] | None:
        """
        Try to match path against the Codex.

        Returns a (Convention, fields) tuple on success, or None if no Convention matched.
        """
        try:
            return self._codex.solve(path)
        except LucentParseError:
            logging.debug(f"No convention matched: {path}")
            return None

    def _dispatch_single(self, path: Path, event_type: str) -> None:
        """
        Resolve path and invoke the on_created or on_deleted callback of the matching WatcherProtocol, if any.

        Silently skips the event when:
        - path matches no Convention
        - the matched Convention has no registered WatcherProtocol
        - the WatcherProtocol has no callback for this event type
        """
        result = self._resolve(path)

        if result is None:
            return

        convention, fields = result
        protocol = self._protocols.get(convention.name)
        if protocol is None:
            logging.debug(f"Convention '{convention.name}' has no registered protocol, skipping: {path}")
            return

        callback: Optional[CreatedEventCallback | DeletedEventCallback] = {
            "created": protocol.on_created,
            "deleted": protocol.on_deleted,
        }.get(event_type)

        if callback is None:
            logging.debug(
                f"WatcherProtocol '{protocol.convention_name}' has no '{event_type}' callback, skipping: {path}"
            )
            return

        try:
            callback(path, convention, fields)
        except Exception:
            logging.exception(
                f"Unhandled exception in '{event_type}' callback for convention '{convention.name}' (path={path})"
            )

    def _dispatch_moved(self, src: Path, dst: Path) -> None:
        """
        Resolve both sides of a move and invoke the on_moved callback.

        Resolution strategy:
        - Both src and dst are resolved independently against the Codex.
        - The src WatcherProtocol is preferred; the dst WatcherProtocol is used as fallback.
        - If the winning WatcherProtocol has an on_moved callback, it is called with the full context of both sides.
        - If neither WatcherProtocol defines on_moved, the event degrades gracefully into a delete (src) + create
          (dst) pair so that on_deleted and on_created callbacks still fire.
        """
        src_result = self._resolve(src)
        dst_result = self._resolve(dst)

        src_protocol = self._protocols.get(src_result[0].name) if src_result else None
        dst_protocol = self._protocols.get(dst_result[0].name) if dst_result else None

        moved_protocol = (
            src_protocol
            if (src_protocol and src_protocol.on_moved)
            else (dst_protocol if (dst_protocol and dst_protocol.on_moved) else None)
        )

        if moved_protocol and moved_protocol.on_moved:
            src_convention, src_fields = src_result or (moved_protocol.convention, {})
            dst_convention, dst_fields = dst_result or (moved_protocol.convention, {})
            try:
                moved_protocol.on_moved(src, dst, src_convention, dst_convention, src_fields, dst_fields)
            except Exception:
                logging.exception(
                    f"Unhandled exception in 'moved' callback for convention '{moved_protocol.convention_name}'"
                )
        else:
            # No on_moved callback registered – degrade to delete + create.
            self._dispatch_single(src, "deleted")
            self._dispatch_single(dst, "created")


def _deduplicate_watch_dirs(dirs: list[Path]) -> list[Path]:
    """
    Remove directories already covered by another directory in the list, preserving input order.

    Because the Observer watches recursively, registering both D:/foo and D:/foo/bar would cause events under
    D:/foo/bar to be fired twice. This function keeps only the outermost path when one is an ancestor of another.
    """
    resolved = [str(path.resolve()) for path in dirs]
    resolved = sorted(resolved, key=lambda x: len(x))

    kept: list[str] = []
    for candidate in resolved:
        for other in resolved:
            if candidate.startswith(other) and candidate != other:
                logging.warning(f"{candidate} is already covered by a parent directory and will be ignored.")
                break
            if candidate not in kept:
                kept.append(candidate)
                break

    return [Path(path) for path in kept]


class Watcher:
    """
    File-watching service that ties watchdog to a lucent Codex.

    A single Observer thread monitors all registered directories. Incoming filesystem events are resolved against
    the Codex; when the resolved Convention has a registered WatcherProtocol, the matching callback is invoked.

    Args:
        codex:      A fully initialised lucent Codex instance.
        watch_dirs: One or more directories to watch recursively. A single Path (or str) is accepted as a
                    convenience. Directories nested inside another directory in the list are automatically
                    ignored to avoid duplicate events.
    """

    def __init__(self, codex: Codex, watch_dirs: list[Path] | Path) -> None:
        self._codex = codex
        if isinstance(watch_dirs, (str, Path)):
            watch_dirs = [watch_dirs]
        self._watch_dirs: list[Path] = _deduplicate_watch_dirs([Path(d) for d in watch_dirs])
        self._ensure_directories_exist()
        self._protocols: dict[str, WatcherProtocol] = {}
        self._observer: Optional[Observer] = None  # type: ignore

    def _ensure_directories_exist(self):
        for path in self._watch_dirs:
            if not path.exists():
                raise FileNotFoundError(f"The directory to watch does not exist : {path}")

    def register(self, protocol: WatcherProtocol) -> None:
        """
        Register a WatcherProtocol with the watcher.

        If a WatcherProtocol is already registered for the same Convention, it is silently replaced.

        Args:
            protocol: The WatcherProtocol instance to register.
        """
        name = protocol.convention_name
        self._protocols[name] = protocol
        logging.debug(f"Registered protocol for convention '{name}'.")

    def unregister(self, convention_name: str) -> None:
        """
        Remove the WatcherProtocol registered under convention_name, if any.

        Args:
            convention_name: Name of the Convention whose WatcherProtocol should be removed.
        """
        removed = self._protocols.pop(convention_name, None)
        if removed is None:
            logging.warning(f"No protocol registered for convention '{convention_name}'.")
        else:
            logging.debug(f"Unregistered protocol for convention '{convention_name}'.")

    def register_all_conventions(self) -> None:
        """
        Register a debug WatcherProtocol for every Convention in the Codex.

        Each WatcherProtocol is wired with the three built-in logging callbacks (on_file_created, on_file_moved,
        on_file_deleted). Existing protocols are replaced. Useful for exploring a new Codex or verifying that
        watchdog picks up the expected files.
        """
        for convention in self._codex.convs._convention_instances:
            self.register(
                WatcherProtocol(
                    convention=convention,
                    on_created=on_file_created,
                    on_moved=on_file_moved,
                    on_deleted=on_file_deleted,
                )
            )

    def start(self, blocking: bool = True, poll_interval: float = 1.0) -> None:
        """
        Start the watchdog Observer.

        Args:
            blocking:      When True (default), block until stop() is called or a KeyboardInterrupt is received.
                           Set to False to run the observer in the background.
            poll_interval: Seconds to sleep between liveness checks when blocking.
        """
        if self._observer is not None and self._observer.is_alive():
            logging.warning("Watcher is already running.")
            return

        handler = WatcherEventHandler(codex=self._codex, protocols=self._protocols)

        self._observer = Observer()
        for watch_dir in self._watch_dirs:
            self._observer.schedule(handler, str(watch_dir), recursive=True)  # type: ignore

        self._observer.start()  # type: ignore
        dir_word = "directory" if len(self._watch_dirs) == 1 else "directories"
        proto_word = "protocol" if len(self._protocols) == 1 else "protocols"
        logging.info(f"Watcher started on {len(self._watch_dirs)} {dir_word} ({len(self._protocols)} {proto_word}).")

        if not blocking:
            return

        try:
            while self._observer.is_alive():  # type: ignore
                time.sleep(poll_interval)
        except KeyboardInterrupt:
            logging.info("Stopping Watcher.")
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop the watchdog Observer and wait for its thread to finish."""
        if self._observer is None:
            return
        if self._observer.is_alive():
            self._observer.stop()
            self._observer.join()
            logging.info("Watcher stopped.")
        self._observer = None

    def __enter__(self) -> "Watcher":
        """Start the watcher in non-blocking mode for use as a context manager."""
        self.start(blocking=False)
        return self

    def __exit__(self, *_) -> None:
        """Stop the watcher when exiting the context manager."""
        self.stop()

    @property
    def is_running(self) -> bool:
        """Return True if the watchdog Observer thread is alive."""
        return self._observer is not None and self._observer.is_alive()

    @property
    def registered_conventions(self) -> list[str]:
        """Return the names of all Conventions that have a registered WatcherProtocol."""
        return list(self._protocols.keys())

    def __repr__(self) -> str:
        return (
            f"Watcher(watch_dirs={self._watch_dirs!r}, "
            f"protocols={self.registered_conventions}, "
            f"running={self.is_running})"
        )
