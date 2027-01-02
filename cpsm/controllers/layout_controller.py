# -*- coding: utf-8 -*-
"""
cpsm.controllers.layout_controller — LayoutController.

Spec sections: §6.7, §6.8, §3.3

Mediates ScreenMapWidget signals → LayoutService + backend operations.
All tmux operations are issued here; the widget emits signals only.

After every tmux operation the split-and-lock invariant (§6.8) is enforced
by calling ``LayoutService.apply_change()``, which captures the live
``#{window_layout}`` string, writes it to ``viewport.custom_layout_string``,
and sets ``viewport.tmux_layout = "custom"``.

The controller marks the configuration dirty after each operation but does
NOT save it — the user must click "Save All" to persist.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import subprocess
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, Literal

from PySide6.QtCore import QObject, Signal, Slot

from cpsm.data.schema import CpsmDocument, ScreenLayout, Viewport
from cpsm.platform.base import MultiplexerBackend, Pane
from cpsm.platform.scope_isolation import ScopeLaunchError
from cpsm.platform.tmux_backend import DedicatedServerError
from cpsm.services.config_service import ConfigService
from cpsm.services.layout_service import LayoutService
from cpsm.services.pane_command import (
    build_pane_command,
    build_shell_command,
    discard_launchers,
    discarding_launchers,
)
from cpsm.services.session_service import SessionService
from cpsm.services.template_service import TemplateService

if TYPE_CHECKING:
    pass

__all__ = ["LayoutController"]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Drop-zone → split direction mapping (§6.7)
# ---------------------------------------------------------------------------

# Maps a drop zone to (direction, before).
# "top" → split vertical with before=True (new pane appears above target).
# "bottom" → split vertical with before=False (new pane below).
# "left" → split horizontal with before=True (new pane left of target).
# "right" → split horizontal with before=False (new pane right of target).
_ZONE_TO_SPLIT: dict[str, tuple[Literal["h", "v"], bool]] = {
    "top": ("v", True),
    "bottom": ("v", False),
    "left": ("h", True),
    "right": ("h", False),
}


def _zone_for_modifiers(zone: str, modifiers: int) -> str:
    """Apply Shift/Ctrl modifier overrides to the detected drop zone.

    Spec §6.7:
        Shift → force horizontal split (left/right) regardless of zone.
        Ctrl  → force vertical split (top/bottom) regardless of zone.
        When both are held, Shift takes precedence.
    """
    from PySide6.QtCore import Qt

    qt_mods = Qt.KeyboardModifier(modifiers)
    if qt_mods & Qt.KeyboardModifier.ShiftModifier:
        # Force horizontal split — treat as "right" edge
        return "right"
    if qt_mods & Qt.KeyboardModifier.ControlModifier:
        # Force vertical split — treat as "bottom" edge
        return "bottom"
    return zone


# ---------------------------------------------------------------------------
# LayoutController
# ---------------------------------------------------------------------------


def _discards_replaced_launchers(slot: Callable[..., None]) -> Callable[..., None]:
    """Delete the launcher files of panes *slot* ended or gave another command."""

    @functools.wraps(slot)
    def _slot(self: Any, *args: Any) -> None:
        with discarding_launchers(self._backend):
            slot(self, *args)

    return _slot


def _reports_refusal(slot: Callable[..., None]) -> Callable[..., bool]:
    """Make *slot* report CPSM's own server answering with an error.

    The result is False when that happened, so the caller can stop too.
    """

    @functools.wraps(slot)
    def _slot(self: Any, *args: Any) -> bool:
        try:
            slot(self, *args)
        except subprocess.CalledProcessError as exc:
            problem = (
                str(exc)
                if isinstance(exc, DedicatedServerError)
                else self._backend.own_server_problem()
            )
            if not isinstance(problem, str):
                raise
            logger.error("%s", problem)
            self.server_refused.emit(problem)
            return False
        return True

    return _slot


class LayoutController(QObject):
    """Mediates ScreenMapWidget drag-drop signals to LayoutService + backend.

    Parameters
    ----------
    config:
        ConfigService for document lookups.
    layout:
        LayoutService that implements the split-and-lock invariant.
    session:
        SessionService for pane-level launch helpers.
    backend:
        MultiplexerBackend (e.g. TmuxBackend) for raw tmux operations.
    templates:
        TemplateService to render placeholder and launcher scripts.
    parent:
        Optional Qt parent object.
    """

    launch_failed: Signal = Signal(str)
    """Emitted with a message when a launch did not get its session scope."""

    server_refused: Signal = Signal(str)
    """Emitted when CPSM's own tmux server answered a drop with an error."""

    action_failed: Signal = Signal(str)
    """Emitted with a message when a pane action did not happen, or was not saved."""

    def __init__(
        self,
        config: ConfigService,
        layout: LayoutService,
        session: SessionService,
        backend: MultiplexerBackend,
        templates: TemplateService,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._layout = layout
        self._session = session
        self._backend = backend
        self._templates = templates

        # Active document and layout — must be set before any slot is called.
        self._doc: CpsmDocument | None = None
        self._screen_layout: ScreenLayout | None = None

        # Dirty flag — set after every operation; cleared on save
        self._dirty: bool = False

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------

    def set_document(self, doc: CpsmDocument) -> None:
        """Set the active CPSM document."""
        self._doc = doc

    def set_screen_layout(self, screen_layout: ScreenLayout) -> None:
        """Set the active ScreenLayout (the one currently shown in the widget)."""
        self._screen_layout = screen_layout

    @property
    def is_dirty(self) -> bool:
        """True if the layout was modified since the last save."""
        return self._dirty

    def mark_clean(self) -> None:
        """Clear the dirty flag (called after the user saves)."""
        self._dirty = False

    # ------------------------------------------------------------------
    # Slots — wired to ScreenMapWidget signals
    # ------------------------------------------------------------------

    @Slot(str, str, str, int)
    @_reports_refusal
    @_discards_replaced_launchers
    def on_drop_connection(
        self,
        connection_id: str,
        target_pane_id: str,
        zone: str,
        modifiers: int,
    ) -> None:
        """Handle a connection dropped onto a pane.

        Returns False (see :func:`_reports_refusal`) if CPSM's own server
        refused it.

        Parameters
        ----------
        connection_id:
            ID of the connection being dropped from the sidebar.
        target_pane_id:
            Pane ID of the drop target.
        zone:
            Drop zone (``"top"``, ``"bottom"``, ``"left"``, ``"right"``,
            or ``"center"``).
        modifiers:
            Qt.KeyboardModifiers integer at drop time.
        """
        if not self._check_ready("on_drop_connection"):
            return
        try:
            self._drop_connection(connection_id, target_pane_id, zone, modifiers)
        except ScopeLaunchError as exc:
            self._report_launch_failure(connection_id, exc)

    def _report_launch_failure(self, what: str, exc: ScopeLaunchError) -> None:
        logger.error("Launch of '%s' failed: %s", what, exc)
        self.launch_failed.emit(f"{what}: {exc}")

    def _drop_connection(
        self, connection_id: str, target_pane_id: str, zone: str, modifiers: int
    ) -> None:
        """Body of :meth:`on_drop_connection`."""
        effective_zone = _zone_for_modifiers(zone, modifiers)
        logger.debug(
            "on_drop_connection conn=%s target=%s zone=%s (effective=%s)",
            connection_id,
            target_pane_id,
            zone,
            effective_zone,
        )

        # Render the launcher for the dropped connection
        assert self._doc is not None  # guarded by _check_ready
        doc = self._doc
        conn = self._config.find_connection(doc, connection_id)
        if conn is None:
            logger.warning("on_drop_connection: connection '%s' not found", connection_id)
            self.action_failed.emit(f"Connection '{connection_id}' was not found.")
            return

        try:
            launcher = self._templates.render(
                conn.launch_profile,
                conn,
                settings=doc.settings,
                templates=doc.launch_templates,
                # Without this the resolver never sees the key list, so a
                # connection with a perfectly good identity_file_ref rendered
                # with no -i -- and therefore no IdentitiesOnly pin either.
                # Every launcher produced by dropping a connection onto a pane
                # was unpinned. session_service passes this at all three of its
                # render() sites; this one was missed.
                ssh_keys=doc.ssh_keys,
            )
        except Exception as exc:
            logger.error("on_drop_connection: failed to render launcher: %s", exc)
            self.action_failed.emit(f"Could not render the launcher of '{connection_id}': {exc}")
            return

        vp = self._find_viewport_for_pane(target_pane_id)
        if vp is None:
            logger.warning("on_drop_connection: viewport for pane '%s' not found", target_pane_id)
            return

        is_empty = self._pane_is_empty(target_pane_id, vp)
        window_target = self._window_target(vp)

        def pane_command() -> str:
            # Built only once a launch is certain, so a cancelled drop leaves
            # no tmpfile, and before any split, so a write failure leaves no
            # empty pane behind.
            return build_pane_command(
                launcher, connection_id, detail=getattr(conn, "project_folder", None) or ""
            )

        if is_empty:
            # Drop on empty slot → respawn without dialog
            self._backend.respawn_pane(target_pane_id, pane_command(), kill_existing=True)
            self._apply_and_lock(vp, window_target, "respawn")

        elif effective_zone == "center":
            # Drop on occupied pane centre → disambiguation dialog
            choice = self._ask_disambiguation(connection_id, target_pane_id)
            if choice == "cancel":
                return
            if choice == "replace":
                self._backend.respawn_pane(target_pane_id, pane_command(), kill_existing=True)
                self._apply_and_lock(vp, window_target, "respawn")
            elif choice == "split-right":
                command = pane_command()
                new_pane = self._backend.split_pane(target_pane_id, "h", before=False)
                with self._removed_on_failure(new_pane.id):
                    self._backend.respawn_pane(new_pane.id, command, kill_existing=True)
                self._apply_and_lock(vp, window_target, "split")
            elif choice == "split-below":
                command = pane_command()
                new_pane = self._backend.split_pane(target_pane_id, "v", before=False)
                with self._removed_on_failure(new_pane.id):
                    self._backend.respawn_pane(new_pane.id, command, kill_existing=True)
                self._apply_and_lock(vp, window_target, "split")

        else:
            # Drop on an edge → split
            direction, before = _ZONE_TO_SPLIT.get(effective_zone, ("h", False))
            command = pane_command()
            new_pane = self._backend.split_pane(target_pane_id, direction, before=before)
            with self._removed_on_failure(new_pane.id):
                self._backend.respawn_pane(new_pane.id, command, kill_existing=True)
            self._apply_and_lock(vp, window_target, "split")

    @contextlib.contextmanager
    def _removed_on_failure(self, pane_id: str) -> Iterator[None]:
        """Around the start of a pane just made: leave no empty pane behind."""
        try:
            yield
        except BaseException:
            self._backend.remove_new_pane(pane_id)
            raise

    @Slot(str, str, str, int)
    @_reports_refusal
    @_discards_replaced_launchers
    def on_drop_pane(
        self,
        src_pane_id: str,
        dst_pane_id: str,
        zone: str,
        modifiers: int,
    ) -> None:
        """Handle a pane dragged onto another pane.

        Returns False (see :func:`_reports_refusal`) if CPSM's own server
        refused it.

        Parameters
        ----------
        src_pane_id:
            Pane ID of the pane being dragged.
        dst_pane_id:
            Pane ID of the drop target.  Empty string means "empty space"
            (pane-drag-out gesture).
        zone:
            Drop zone.
        modifiers:
            Qt.KeyboardModifiers integer at drop time.
        """
        if not self._check_ready("on_drop_pane"):
            return

        effective_zone = _zone_for_modifiers(zone, modifiers)
        logger.debug(
            "on_drop_pane src=%s dst=%s zone=%s (effective=%s)",
            src_pane_id,
            dst_pane_id,
            zone,
            effective_zone,
        )

        from PySide6.QtCore import Qt

        shift_held = bool(Qt.KeyboardModifier(modifiers) & Qt.KeyboardModifier.ShiftModifier)

        if not dst_pane_id:
            # Pane dragged to empty space
            if shift_held:
                # Shift+drag-out → kill source
                self._backend.kill_pane(src_pane_id)
            else:
                # Normal drag-out → break_pane detached
                try:
                    self._backend.break_pane(src_pane_id, detached=True)
                except RuntimeError as exc:
                    # Only the reply was unusable if the pane is out on its own.
                    if not self._alone_in_window(src_pane_id):
                        raise
                    logger.warning("on_drop_pane: %s was moved out, but %s", src_pane_id, exc)
            # No apply_change needed (pane removed from window)
            return

        src_vp = self._find_viewport_for_pane(src_pane_id)
        dst_vp = self._find_viewport_for_pane(dst_pane_id)

        if src_vp is None or dst_vp is None:
            logger.warning(
                "on_drop_pane: could not find viewports for src=%s dst=%s",
                src_pane_id,
                dst_pane_id,
            )
            return

        same_window = src_vp.id == dst_vp.id
        window_target = self._window_of(dst_vp, dst_pane_id)

        if same_window:
            self._backend.swap_panes(src_pane_id, dst_pane_id)
            # A drag is a move: the pane id follows its process, so respawning
            # it would kill what was dragged.  Only an exited pane is cleared.
            source = self._pane(src_pane_id)
            if effective_zone != "center" and source is not None and source.dead:
                try:
                    self._backend.respawn_pane(
                        src_pane_id, self._placeholder_command(src_vp), kill_existing=True
                    )
                except Exception as exc:
                    logger.warning("on_drop_pane: placeholder respawn failed: %s", exc)
                    self.action_failed.emit(f"The exited pane {src_pane_id} was not cleared: {exc}")
            self._apply_and_lock(dst_vp, window_target, "swap")
        else:
            # Cross-viewport drag
            src_window = self._window_of(src_vp, src_pane_id)
            if self._backend.same_server(src_pane_id, window_target) is False:
                message = (
                    f"Pane {src_pane_id} and '{window_target}' are on different tmux servers; "
                    "not moved."
                )
                logger.warning("on_drop_pane: %s", message)
                self.action_failed.emit(message)
                return
            # Break source pane → placeholder in source window.  A pane alone
            # in its window has nothing to break out of (and tmux would move
            # the window to another session); move_pane takes it as it is.
            alone = self._alone_in_window(src_pane_id)
            try:
                if not alone:
                    try:
                        self._backend.break_pane(src_pane_id, detached=True)
                    except RuntimeError as exc:
                        # tmux's reply was unusable; the move does not need it.
                        logger.warning("on_drop_pane: moving %s on, but %s", src_pane_id, exc)
                # Move broken pane to destination window
                self._backend.move_pane(src_pane_id, window_target)
            except Exception as exc:
                # It holds the user's work: never removed, only reported.
                if alone or not self._alone_in_window(src_pane_id):
                    raise
                message = (
                    f"Pane {src_pane_id} could not be moved. It is still running, "
                    "in a window of its own in its session."
                )
                logger.warning("on_drop_pane: %s", message)
                raise RuntimeError(message) from exc
            # Apply split at drop zone if not center
            if effective_zone != "center":
                direction, before = _ZONE_TO_SPLIT.get(effective_zone, ("h", False))
                new_pane = self._backend.split_pane(dst_pane_id, direction, before=before)
                # The split starts a bare shell outside any session scope;
                # restart it inside one.  Without isolation the command is
                # plain "bash" and the user's default shell is left alone.
                shell = build_shell_command(f"shell-{dst_vp.id}")
                if shell != "bash":
                    try:
                        with self._removed_on_failure(new_pane.id):
                            self._backend.respawn_pane(new_pane.id, shell, kill_existing=True)
                    except ScopeLaunchError as exc:
                        self._report_launch_failure(new_pane.id, exc)
            self._apply_and_lock(dst_vp, window_target, "split")
            # Also capture source window if still valid
            with contextlib.suppress(Exception):
                self._backend.capture_layout(src_window)

    @Slot(str)
    def on_remove_pane(self, pane_id: str) -> None:
        """Remove a pane from the layout (right-click → Remove from Layout).

        Behaviour depends on ``settings.layout_preserve_on_remove``:
          - True (default) → respawn with placeholder (geometry preserved).
          - False → kill_pane.
        """
        if not self._check_ready("on_remove_pane"):
            return

        assert self._doc is not None  # guarded by _check_ready
        assert self._screen_layout is not None  # guarded by _check_ready
        doc = self._doc
        vp = self._find_viewport_for_pane(pane_id)
        if vp is None:
            logger.warning("on_remove_pane: viewport for pane '%s' not found", pane_id)
            return

        pane_index = self._find_pane_index(pane_id, vp)
        window_target = self._window_target(vp)

        # Only the preserve-geometry path respawns, so only it needs a script.
        placeholder = build_shell_command(f"shell-{vp.id}")
        if doc.settings.layout_preserve_on_remove:
            try:
                placeholder = self._placeholder_command(vp)
            except Exception as exc:
                logger.error("on_remove_pane: could not render placeholder: %s", exc)

        layout = self._screen_layout
        try:
            new_layout = self._layout.remove_pane(
                doc,
                layout,
                vp,
                pane_index,
                window_target=window_target,
                pane_target=pane_id,
                placeholder_command=placeholder,
            )
        except ScopeLaunchError as exc:
            self._report_launch_failure(pane_id, exc)
            return
        self._screen_layout = new_layout
        self._dirty = True
        logger.debug("on_remove_pane: pane '%s' removed", pane_id)

    @Slot(str)
    def on_kill_pane(self, pane_id: str) -> None:
        """Kill a pane unconditionally (right-click → Kill Pane).

        This always kills regardless of ``layout_preserve_on_remove``.
        """
        if not self._check_ready("on_kill_pane"):
            return

        logger.debug("on_kill_pane: killing pane '%s'", pane_id)
        commands: list[str] = []
        with contextlib.suppress(Exception):
            commands = [p.start_command for p in self._backend.list_panes(None) if p.id == pane_id]
        try:
            self._backend.kill_pane(pane_id)
        except Exception as exc:
            logger.error("on_kill_pane: backend.kill_pane failed: %s", exc)
            self.action_failed.emit(f"Pane {pane_id} was not killed: {exc}")
            return
        discard_launchers(self._backend, commands)

        # Capture layout of the owning viewport if possible
        vp = self._find_viewport_for_pane(pane_id)
        if vp is not None:
            window_target = self._window_target(vp)
            self._apply_and_lock(vp, window_target, "split")
        self._dirty = True

    @Slot(str, int, int)
    def on_resize_pane(self, pane_id: str, w: int, h: int) -> None:
        """Resize a pane and capture-and-lock the result.

        Parameters
        ----------
        pane_id:
            tmux pane target.
        w, h:
            New width and height in cells.
        """
        if not self._check_ready("on_resize_pane"):
            return

        logger.debug("on_resize_pane: pane='%s' w=%d h=%d", pane_id, w, h)
        try:
            self._backend.resize_pane(pane_id, w, h)
        except Exception as exc:
            logger.error("on_resize_pane: backend.resize_pane failed: %s", exc)
            self.action_failed.emit(f"Pane {pane_id} was not resized: {exc}")
            return

        vp = self._find_viewport_for_pane(pane_id)
        if vp is not None:
            window_target = self._window_target(vp)
            self._apply_and_lock(vp, window_target, "resize")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _check_ready(self, slot_name: str) -> bool:
        """Return True if doc and screen_layout are set; log warning otherwise."""
        if self._doc is None:
            logger.warning("%s: no active document set on LayoutController", slot_name)
            return False
        if self._screen_layout is None:
            logger.warning("%s: no active screen_layout set on LayoutController", slot_name)
            return False
        return True

    def _placeholder_command(self, vp: Viewport) -> str:
        """Return the pane command for an empty-slot placeholder in *vp*."""
        return build_pane_command(
            self._templates.render_placeholder(), f"placeholder-{vp.id}", isolate=False
        )

    def _find_viewport_for_pane(self, pane_id: str) -> Viewport | None:
        """Return the Viewport that contains *pane_id*, or None."""
        if self._screen_layout is None:
            return None
        for monitor in self._screen_layout.monitors:
            for vp in monitor.viewports:
                for pane in vp.panes:
                    if pane.connection_id == pane_id:
                        return vp
                # Also check by empty-slot synthetic id pattern
                for i, _pane in enumerate(vp.panes):
                    synthetic = f"__empty_{i}"
                    if pane_id == synthetic:
                        return vp
        return None

    def _window_target(self, vp: Viewport) -> str:
        """Return the tmux target of *vp*'s window, qualified with its session.

        A bare window name is matched in whichever session (and on whichever
        server) tmux picks.  The session is the running group session this
        layout and monitor were launched into: its first viewport is window 0
        and later ones are windows named after the viewport.  With no such
        session the bare name is all there is.
        """
        name = vp.tmux_window_name or vp.id
        if self._doc is None or self._screen_layout is None:
            return name
        position = next(
            (
                (mon_idx, vp_idx)
                for mon_idx, monitor in enumerate(self._screen_layout.monitors)
                for vp_idx, candidate in enumerate(monitor.viewports)
                if candidate.id == vp.id
            ),
            None,
        )
        groups = [g for g in self._doc.groups if g.default_layout_id == self._screen_layout.id]
        if position is None or not groups:
            return name
        mon_idx, vp_idx = position
        try:
            sessions = self._backend.list_sessions()
        except Exception:
            sessions = self._backend.list_sessions_available()
        running = {s.name for s in sessions}
        for group in groups:
            session = f"cpsm-group-{group.id}-mon-{mon_idx}"
            if session in running:
                return f"{session}:{0 if vp_idx == 0 else name}"
        return name

    def _window_of(self, vp: Viewport, pane_id: str) -> str:
        """Like :meth:`_window_target`, falling back to where *pane_id* is now.

        Without a running group session the bare window name would be looked up
        on the dedicated server, even for a pane that is on a legacy one.
        """
        target = self._window_target(vp)
        if ":" in target:
            return target
        pane = self._pane(pane_id)
        return target if pane is None else f"{pane.session}:{pane.window_index}"

    def _pane(self, pane_id: str) -> Pane | None:
        """Return the tmux pane *pane_id*, or None when no server reports it."""
        return next((p for p in self._backend.list_panes_available() if p.id == pane_id), None)

    def _alone_in_window(self, pane_id: str) -> bool:
        panes = list(self._backend.list_panes_available())
        source = next((p for p in panes if p.id == pane_id), None)
        if source is None:
            return False
        where = (source.session, source.window_index)
        return sum((p.session, p.window_index) == where for p in panes) == 1

    def _find_pane_index(self, pane_id: str, vp: Viewport) -> int:
        """Return the zero-based index of *pane_id* within *vp.panes*, or 0."""
        for i, pane in enumerate(vp.panes):
            if pane.connection_id == pane_id:
                return i
        return 0

    def _pane_is_empty(self, pane_id: str, vp: Viewport) -> bool:
        """Return True if a drop may take over the pane *pane_id* without asking.

        A tmux pane id matches no connection id, so it is looked up: only a
        placeholder or an exited pane is empty, and an unknown one is not.
        """
        if any(pane.connection_id == pane_id for pane in vp.panes):
            return False
        if not pane_id.startswith("%"):
            return True
        live = self._pane(pane_id)
        return live is not None and (
            live.dead or "cpsm-launcher-placeholder-" in (live.start_command or "")
        )

    def _apply_and_lock(
        self,
        vp: Viewport,
        window_target: str,
        change_kind: Literal["split", "swap", "resize", "respawn"],
    ) -> None:
        """Invoke LayoutService.apply_change and mark dirty."""
        if self._doc is None or self._screen_layout is None:
            return
        try:
            new_layout = self._layout.apply_change(
                self._doc,
                self._screen_layout,
                vp,
                change_kind=change_kind,
                window_target=window_target,
            )
            self._screen_layout = new_layout
            self._dirty = True
        except Exception as exc:
            logger.error("_apply_and_lock: apply_change failed: %s", exc)
            self.action_failed.emit(
                f"The change was made in tmux but not saved to the layout: {exc}"
            )

    def _ask_disambiguation(self, connection_id: str, pane_id: str) -> str:
        """Show DropDisambiguationDialog and return the user's choice.

        Imported lazily to avoid circular imports and to allow tests to
        patch the dialog class.
        """
        from cpsm.ui.dialogs.drop_disambiguation import DropDisambiguationDialog

        return DropDisambiguationDialog.ask(
            connection_name=connection_id,
            pane_label=pane_id,
        )
