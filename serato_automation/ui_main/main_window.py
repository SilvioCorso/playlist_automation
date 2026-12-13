"""Auto-generated from the former ui_main.py monolith. See docs/contesto.md."""
import os
import sys
import re
import json
import html as html_module
import hashlib
from datetime import datetime
from typing import List, Optional

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QLineEdit, QTextEdit, QFileDialog,
    QTableWidget, QTableWidgetItem, QHeaderView, QProgressBar,
    QGroupBox, QMessageBox, QFrame, QTabWidget, QSizePolicy,
    QDialog, QMenu, QStyledItemDelegate, QComboBox, QProgressDialog,
    QSlider, QStyle, QStyleOptionSlider, QSpinBox,
    QStackedWidget, QGridLayout, QScrollArea, QCheckBox, QToolTip,
    QTextBrowser, QToolButton,
)
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtCore import Qt, QThread, Signal, QTimer, QUrl, QRect, QEvent
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QDragEnterEvent, QDropEvent,
                            QKeySequence, QShortcut, QPainter, QPen, QTextDocument)

from serato_automation.config import load_config, save_config, get_config_dir
from serato_automation.i18n import tr, init_language, set_language, get_column_headers, detect_os_language
from serato_automation.playlist_parser import PlaylistParser, PlaylistTrack
from serato_automation.library_reader import LibraryReader, normalize_string
from serato_automation.track_matcher import (
    TrackMatcher, MatchResult, MatchConfidence, CandidateMatch, compute_word_colors,
)
from serato_automation.crate_writer import (
    CrateWriter, find_serato_subcrates, validate_crate_drive, get_drive_letter,
    get_volume_label, get_volume_serial, get_volume_identifier,
    remap_path_to_current_drive,
)
from serato_automation import serato_database
from serato_automation import branding
from serato_automation import ui_theme
from serato_automation.log_handler import setup_logging, get_log_file_path

from .constants import *
from .styles import *
from .helpers import *
from .workers import *
from .widgets import *
from .results_table import *
from .dialogs import *

class MainWindow(QMainWindow):

    def __init__(self):
        super().__init__()
        self._logger = setup_logging()
        self._log_path = get_log_file_path()
        self._logger.info(branding.log_startup_message())

        self.config = load_config()
        init_language(self.config.get("language", "auto"))
        self.library_tracks: List = []
        self.match_results: List[MatchResult] = []
        self.current_crate_path: Optional[str] = None
        self._library_cache_loaded = False
        self._scan_worker = None
        self._match_worker = None
        self._title_locks = self._load_title_locks()
        self._locks_changed_in_session = False
        self._current_theme = self.config.get("theme", "light")
        self.serato_subcrates = None
        self._tab_fullscreen_index: Optional[int] = None

        # --- Audio player (shared single QMediaPlayer) ---
        # Constructed defensively: on Windows Server / RDP sessions without
        # audio, or machines with the audio service disabled, QAudioOutput can
        # fail. We degrade gracefully (player column disabled) instead of crashing.
        # NOTE: errorOccurred is connected in its own try/except so a PySide6
        # version without that signal (or a signature change) does NOT disable
        # the whole player — playback/seek/position must keep working.
        self._player_available = False
        self._player_current_row = -1
        # Which table owns the playing row: "results" | "editing" | None.
        # Lets the shared QMediaPlayer drive PlayerCellWidgets in BOTH tables.
        self._player_current_source = None
        # Direct reference to the PlayerCellWidget currently playing. Captured
        # via sender() at play time so state/position updates reach the widget
        # WITHOUT any row/source lookup (which could miss on edge cases and
        # leave the button stuck on 'play' / the slider without a duration).
        self._player_active_widget = None
        try:
            self._player = QMediaPlayer(self)
            self._audio_output = QAudioOutput(self)
            self._player.setAudioOutput(self._audio_output)
            self._audio_output.setVolume(0.7)
            self._player.positionChanged.connect(self._on_player_position_changed)
            self._player.playbackStateChanged.connect(self._on_player_state_changed)
            try:
                self._player.durationChanged.connect(self._on_player_duration_changed)
            except Exception:
                pass  # older Qt: no durationChanged — positionChanged carries duration
            try:
                self._player.errorOccurred.connect(self._on_player_error)
            except Exception:
                pass  # signal absent on some PySide6 builds — non-fatal
            self._player_available = True
        except Exception as e:
            self._logger.warning("Audio player non disponibile: %s", e)
            self._player = None
            self._audio_output = None

        self._build_ui()
        self._restore_settings()
        self._check_serato()
        self._auto_load_library()

    # ------------------------------------------------------------------
    # Audio Player (shared QMediaPlayer + QAudioOutput)
    # ------------------------------------------------------------------

    def _on_player_error(self, error, error_string):
        """Handle QMediaPlayer errors without crashing — log and keep going."""
        self._logger.warning("QMediaPlayer error: %s (%s)", error_string, error)

    def _safe_active_player_widget(self):
        """Return the active PlayerCellWidget ONLY if its C++ object is still
        alive; else clear the player state + stop and return None.

        A PlayerCellWidget can be destroyed when its accordion group table is
        rebuilt or removed (after a delete that drops the group below 2
        members). Accessing a deleted widget raises RuntimeError under PySide6,
        which — fired from a QMediaPlayer signal slot — corrupts the event loop
        and freezes the UI. This guard is the root-cause fix for the recurring
        'accordion disappears then UI freezes' crash.
        """
        pw = getattr(self, "_player_active_widget", None)
        if pw is None:
            return self._get_active_player_widget()
        try:
            _ = pw.slider  # probe — raises RuntimeError if the C++ object is gone
            return pw
        except Exception:
            self._player_active_widget = None
            self._player_current_row = -1
            self._player_current_source = None
            self._pending_player_widget = None
            if getattr(self, "_player_available", False):
                try:
                    self._player.stop()
                except Exception:
                    pass
            return None

    def _on_player_duration_changed(self, duration):
        """Media duration became known (may arrive AFTER playback starts on
        Windows). Force the active row's slider range to the real duration so
        seek-clicks map to the right position and the bar reflects track length.
        """
        if not self._player_available or duration <= 0:
            return
        pw = self._safe_active_player_widget()
        if pw:
            try:
                pw.update_position(self._player.position(), duration)
            except Exception:
                self._safe_active_player_widget()  # clears stale ref

    def _get_active_player_widget(self):
        """Return the PlayerCellWidget for the row currently playing.

        The active row may live in the Results table OR the Editing table
        (self._player_current_source tells us which). Centralising this lookup
        keeps the shared QMediaPlayer in sync across both tables.

        Fallback: if the source-aware lookup misses (e.g. source flag out of
        sync after an edge case), scan both tables at the current row before
        giving up — so state/position updates always reach the widget that's
        actually playing.
        """
        from serato_automation.ui_main.widgets import PlayerCellWidget
        row = self._player_current_row
        if row < 0:
            return None
        src = self._player_current_source
        if src == "editing":
            if hasattr(self, "editing_table"):
                w = self.editing_table.cellWidget(row, E_COL_PLAYER)
                if isinstance(w, PlayerCellWidget):
                    return w
            # The shared "editing" source also covers the Library Search tab —
            # check its table if the editing_table didn't have the widget.
            if hasattr(self, "search_table"):
                w = self.search_table.cellWidget(row, E_COL_PLAYER)
                if isinstance(w, PlayerCellWidget):
                    return w
        elif src == "results":
            w = self.results_table.get_player_widget(row)
            if w:
                return w
        # Fallback scan: try results first, then editing, then search.
        w = self.results_table.get_player_widget(row)
        if w:
            return w
        if hasattr(self, "editing_table"):
            w = self.editing_table.cellWidget(row, E_COL_PLAYER)
            if isinstance(w, PlayerCellWidget):
                return w
        if hasattr(self, "search_table"):
            w = self.search_table.cellWidget(row, E_COL_PLAYER)
            if isinstance(w, PlayerCellWidget):
                return w
        return None

    def _player_play_row(self, row: int):
        """Play audio for the given RESULTS-table row — stop previous first."""
        if not self._player_available:
            return
        # Same results row already active: resume from pause, or reload+replay
        # if the track ended (StoppedState).
        if (self._player_current_source == "results"
                and self._player_current_row == row):
            state = self._player.playbackState()
            if state == QMediaPlayer.PlaybackState.PausedState:
                self._player.play()
                return
            if state == QMediaPlayer.PlaybackState.PlayingState:
                return  # already playing
            # StoppedState: the track ended (or was stopped after an auto-save
            # wrote tags to its file). Fall through to reload the source + replay
            # from the start so the user can replay the same row without first
            # clicking another row's player.
        # Stop whatever is playing in EITHER table first.
        if self._player_current_row >= 0:
            self._player_stop_current()
        if row < 0 or row >= len(self.match_results):
            return
        result = self.match_results[row]
        if not result.is_effectively_matched or not result.library_track:
            return
        filepath = result.library_track.filepath
        if not filepath or not os.path.isfile(filepath):
            return
        self._player_current_row = row
        self._player_current_source = "results"
        # Pick up the widget the PlayerCellWidget stashed before emitting (so we
        # don't depend on sender() — returns None through the accordion lambda).
        self._player_active_widget = getattr(self, "_pending_player_widget", None) or self.sender() or self.results_table.get_player_widget(row)
        self._pending_player_widget = None
        url = QUrl.fromLocalFile(os.path.abspath(filepath))
        self._player.setSource(url)
        self._player.play()

    def _player_play_editing_row(self, row: int):
        """Play audio for the given EDITING-table row (main editing table)."""
        self._player_play_editing_tracks(row, getattr(self, "_row_tracks", []))

    def _player_play_editing_tracks(self, row: int, tracks):
        """Play audio for *row* in the EDITING context, using an explicit
        *tracks* list (so each Advanced-Duplicates accordion group can play its
        own rows without touching the global self._row_tracks).
        """
        if not self._player_available:
            return
        if (self._player_current_source == "editing"
                and self._player_current_row == row
                and getattr(self, "_player_editing_tracks", None) is tracks):
            state = self._player.playbackState()
            if state == QMediaPlayer.PlaybackState.PausedState:
                # Resume from pause.
                self._player.play()
                return
            if state == QMediaPlayer.PlaybackState.PlayingState:
                # Already playing this row — nothing to do.
                return
            # StoppedState: the track ended (or was stopped after an auto-save
            # wrote tags to its file). Fall through to reload the source + replay
            # from the start. Without this, the user would have to click ANOTHER
            # row's player first to reset _player_current_row before being able
            # to replay the same row.
        if self._player_current_row >= 0:
            self._player_stop_current()
        if row < 0 or row >= len(tracks):
            return
        track = tracks[row]
        filepath = getattr(track, "filepath", "") or ""
        if not filepath or not os.path.isfile(filepath):
            return
        self._player_editing_tracks = tracks
        self._player_current_row = row
        self._player_current_source = "editing"
        # Pick up the widget the PlayerCellWidget stashed before emitting —
        # works for the main editing table AND for any Advanced-Duplicates
        # accordion group table (where the play_handler is a lambda and
        # sender() would return None).
        self._player_active_widget = getattr(self, "_pending_player_widget", None) or self.sender()
        self._pending_player_widget = None
        url = QUrl.fromLocalFile(os.path.abspath(filepath))
        self._player.setSource(url)
        self._player.play()

    def _player_pause(self):
        """Pause the currently playing track."""
        if not self._player_available:
            return
        if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._player.pause()

    def _player_stop_current(self):
        """Stop playback and reset the player widget for the current row
        (whichever table it lives in)."""
        if not self._player_available:
            return
        pw = self._safe_active_player_widget()
        if pw:
            try:
                pw.set_playing(False)
            except Exception:
                pass
        try:
            self._player.stop()
        except Exception:
            pass
        self._player_current_row = -1
        self._player_current_source = None
        self._player_active_widget = None

    def _player_seek(self, position: int):
        """Seek to *position* (ms) AND resume playback from there.

        Clicking the slider groove (mid-bar) must both reposition to the right
        second AND play — 'se clicco a metà della barretta deve posizionarmi e
        riprodurre'. If a track is loaded we always resume after setPosition so
        the DJ hears the audio from the clicked point.

        Safety mapping: if the slider range was not yet set to the real track
        duration (still the default 0..1000, which happens when duration()
        arrived late), the incoming *position* is in 0..1000 — we map it
        proportionally to 0..duration so the seek lands at the right second,
        and fix the slider range so future clicks are correct.
        """
        if not self._player_available:
            return
        if self._player_current_row < 0:
            return
        duration = self._player.duration()
        # Use the SAFE accessor — _player_active_widget may point at a
        # PlayerCellWidget whose C++ object was destroyed (accordion group
        # rebuilt mid-playback). Accessing pw.slider then raises RuntimeError
        # inside a signal slot -> event-loop corruption. Every other player
        # slot uses _safe_active_player_widget(); _player_seek was the only
        # one that didn't.
        pw = self._safe_active_player_widget()
        if pw and duration > 0:
            smax = pw.slider.maximum()
            if 0 < smax < duration:
                # slider range is the default (1000), not the real duration:
                # map the click proportionally and fix the range.
                position = int(position * duration / smax)
                pw.update_position(self._player.position(), duration)
        self._player.setPosition(position)
        # Resume from the new position unless we're already playing.
        if self._player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self._player.play()

    def _on_player_position_changed(self, position: int):
        """Update the slider of the currently playing row."""
        if not self._player_available:
            return
        pw = self._safe_active_player_widget()
        if pw:
            try:
                duration = self._player.duration()
                pw.update_position(position, duration)
            except Exception:
                self._safe_active_player_widget()  # clears stale ref

    def _on_player_state_changed(self, state):
        """Update play/pause button when playback state changes."""
        if not self._player_available:
            return
        pw = self._safe_active_player_widget()
        if not pw:
            return

        try:
            if state == QMediaPlayer.PlaybackState.PlayingState:
                pw.set_playing(True)
            elif state == QMediaPlayer.PlaybackState.PausedState:
                pw.set_playing(False)
            elif state == QMediaPlayer.PlaybackState.StoppedState:
                pw.set_playing(False)
                # Reset the slider to 0 on stop (a track that ended naturally
                # leaves the slider at the end position, because
                # pw.update_position(0, 0) early-returns when duration<=0).
                # Keep the button ENABLED so the user can replay the track.
                try:
                    pw.slider.blockSignals(True)
                    pw.slider.setValue(0)
                    pw.slider.blockSignals(False)
                except Exception:
                    pass
        except Exception:
            self._safe_active_player_widget()  # widget destroyed mid-signal — clear

    def _player_cleanup(self):
        """Stop player and reset all player widgets — called on close."""
        if not self._player_available:
            return
        self._player.stop()
        self._player.setSource(QUrl())
        self._player_current_row = -1

    # ------------------------------------------------------------------
    # UI construction (decomposed into focused builders)
    # ------------------------------------------------------------------

    def _build_ui(self):
        self.setWindowTitle(branding.window_title())
        self.setMinimumSize(1100, 800)
        self.resize(1300, 900)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setSpacing(10)
        root.setContentsMargins(12, 8, 12, 8)

        self._header_bar = self._build_header_bar()
        root.addWidget(self._header_bar)
        root.addWidget(self._build_config_group())
        root.addWidget(self._build_tools_group())
        self._fs_bar = self._build_fullscreen_bar()
        root.addWidget(self._fs_bar)
        self.tabs = self._build_tab_widget()
        root.addWidget(self.tabs, stretch=1)
        self._footer_bar = self._build_footer_bar()
        root.addWidget(self._footer_bar)

        self._fs_escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._fs_escape.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._fs_escape.activated.connect(self._exit_tab_fullscreen)
        self._fs_escape.setEnabled(False)

        self.statusBar().showMessage(tr("status_ready"))
        self._apply_theme(self._current_theme)

    def _build_header_bar(self) -> QWidget:
        """Branded top bar: title, version, quick access to Pro / Wizard / Settings."""
        bar = QWidget()
        bar.setObjectName("headerBar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(14, 8, 14, 8)
        row.setSpacing(10)

        left = QVBoxLayout()
        left.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._lbl_app_title = QLabel(branding.APP_NAME)
        self._lbl_app_title.setObjectName("headerTitle")
        title_row.addWidget(self._lbl_app_title)
        self._lbl_version = QLabel(f"v{branding.APP_VERSION}")
        self._lbl_version.setObjectName("versionBadge")
        title_row.addWidget(self._lbl_version)
        title_row.addStretch()
        left.addLayout(title_row)
        self._lbl_tagline = QLabel(tr("app_tagline"))
        self._lbl_tagline.setObjectName("headerTagline")
        left.addWidget(self._lbl_tagline)
        row.addLayout(left, stretch=1)

        self._btn_pro = QPushButton(tr("btn_pro_upgrade"))
        self._btn_pro.setObjectName("proBtn")
        set_button_alt(self._btn_pro, "btn_pro_upgrade_tt")
        self._btn_pro.clicked.connect(self._open_pro_dialog)
        self._btn_pro.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        row.addWidget(self._btn_pro)

        self._btn_wizard = QPushButton(tr("btn_wizard"))
        self._btn_wizard.setObjectName("wizardBtn")
        self._btn_wizard.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        set_button_alt(self._btn_wizard, "btn_wizard_tt")
        self._btn_wizard.clicked.connect(self._open_quick_guide)
        row.addWidget(self._btn_wizard)

        self._btn_settings = QPushButton(tr("btn_settings"))
        self._btn_settings.setObjectName("settingsBtn")
        self._btn_settings.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        set_button_alt(self._btn_settings, "btn_settings_tt")
        self._btn_settings.clicked.connect(self._open_settings)
        row.addWidget(self._btn_settings)

        return bar

    def _build_footer_bar(self) -> QWidget:
        """Bottom bar: feedback, website, help links, vendor branding."""
        bar = QWidget()
        bar.setObjectName("footerBar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(10, 4, 10, 4)
        row.setSpacing(4)

        self._btn_feedback = _link_button(
            tr("btn_feedback"), branding.URL_FEEDBACK, "btn_feedback_tt"
        )
        row.addWidget(self._btn_feedback)

        self._btn_website = _link_button(
            tr("btn_website"), branding.URL_WEBSITE, "btn_website_tt"
        )
        row.addWidget(self._btn_website)

        row.addStretch()

        self._lbl_footer_brand = QLabel(tr("footer_brand", vendor=branding.APP_VENDOR))
        self._lbl_footer_brand.setObjectName("footerBrand")
        self._lbl_footer_brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self._lbl_footer_brand)

        row.addStretch()

        self._btn_algo_doc = QPushButton(tr("btn_algo_doc"))
        self._btn_algo_doc.setObjectName("guideBtn")
        set_button_alt(self._btn_algo_doc, "btn_algo_doc_tt")
        self._btn_algo_doc.clicked.connect(self._show_algorithm_doc)
        row.addWidget(self._btn_algo_doc)

        self._btn_open_log = QPushButton(tr("btn_open_log"))
        set_button_alt(self._btn_open_log, "btn_open_log_tt", path=self._log_path)
        self._btn_open_log.clicked.connect(self._open_log_file)
        row.addWidget(self._btn_open_log)

        return bar

    def _open_pro_dialog(self):
        ProUpgradeDialog(self, theme=self._current_theme).exec()

    def _build_fullscreen_bar(self) -> QWidget:
        """Top bar shown in tab fullscreen mode: menu + title + exit."""
        bar = QWidget()
        bar.setObjectName("fullscreenBar")
        bar.setVisible(False)
        row = QHBoxLayout(bar)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(8)

        self._fs_menu_btn = QToolButton()
        self._fs_menu_btn.setText(tr("btn_fs_menu"))
        self._fs_menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._fs_menu_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._fs_menu = QMenu(self)
        self._fs_menu_btn.setMenu(self._fs_menu)
        row.addWidget(self._fs_menu_btn)

        self._fs_title = QLabel("")
        self._fs_title.setStyleSheet("font-weight: bold;")
        row.addWidget(self._fs_title, stretch=1)
        return bar

    def _toggle_tab_fullscreen(self, tab_index: int):
        if self._tab_fullscreen_index == tab_index:
            self._exit_tab_fullscreen()
        else:
            self._enter_tab_fullscreen(tab_index)

    def _enter_tab_fullscreen(self, tab_index: int):
        if self._tab_fullscreen_index is not None:
            return
        if not self.tabs.isTabEnabled(tab_index):
            return
        self._tab_fullscreen_index = tab_index
        self._header_bar.setVisible(False)
        self.grp_config.setVisible(False)
        self.grp_tools.setVisible(False)
        self._footer_bar.setVisible(False)
        self.tabs.tabBar().hide()
        self._fs_bar.setVisible(True)
        self.tabs.setCurrentIndex(tab_index)
        titles = {1: tr("tab_results"), 2: tr("tab_editing")}
        self._fs_title.setText(titles.get(tab_index, ""))
        self._populate_fs_menu(tab_index)
        self._fs_escape.setEnabled(True)
        self.statusBar().showMessage(tr("fs_status_hint"))
        self._update_fs_button_labels()

    def _exit_tab_fullscreen(self):
        if self._tab_fullscreen_index is None:
            return
        self._tab_fullscreen_index = None
        self._header_bar.setVisible(True)
        self.grp_config.setVisible(True)
        self.grp_tools.setVisible(True)
        self._footer_bar.setVisible(True)
        self.tabs.tabBar().show()
        self._fs_bar.setVisible(False)
        self._fs_escape.setEnabled(False)
        self.statusBar().showMessage(tr("status_ready"))
        self._update_fs_button_labels()

    def _update_fs_button_labels(self):
        """Toggle toolbar fullscreen buttons between enter/exit labels."""
        for tab_index, btn in ((1, self._btn_results_fs), (2, self._btn_editing_fs)):
            if btn is None:
                continue
            active = self._tab_fullscreen_index == tab_index
            btn.setText(tr("btn_exit_fullscreen") if active else tr("btn_fullscreen"))
            set_button_alt(btn, "btn_exit_fullscreen_tt" if active else "btn_fullscreen_tt")
            if active:
                btn.setObjectName("primaryBtn")
            else:
                btn.setObjectName("")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _populate_fs_menu(self, tab_index: int):
        self._fs_menu.clear()
        if tab_index == 1:
            for key, slot in (
                ("btn_clean_library", self._clean_library),
                ("btn_find_diff", self._find_differences),
                ("btn_duplicates", self._find_duplicates),
            ):
                self._fs_menu.addAction(tr(key), slot)
            self._fs_menu.addSeparator()
            self._fs_menu.addAction(tr("btn_create_crate"), self._create_crate)
            self._fs_menu.addAction(tr("btn_create_crate_clean"), self._create_crate_and_clean)
            self._fs_menu.addAction(tr("btn_save_missing"), self._save_missing)
            self._fs_menu.addSeparator()
            self._fs_menu.addAction(tr("btn_settings"), self._open_settings)
        elif tab_index == 2:
            self._fs_menu.addAction(tr("edit_search_btn"), self._clean_library)
            self._fs_menu.addAction(tr("btn_duplicates"), self._find_duplicates)
            self._fs_menu.addAction(tr("btn_duplicates_advanced"), self._find_advanced_duplicates)
            self._fs_menu.addSeparator()
            self._fs_menu.addAction(tr("sort_acc_asc"), lambda: self._sort_via_menu(True))
            self._fs_menu.addAction(tr("sort_acc_desc"), lambda: self._sort_via_menu(False))
            self._fs_menu.addSeparator()
            self._fs_menu.addAction(tr("edit_save_all_btn"), self._editing_save_all)
            self._fs_menu.addAction(tr("edit_update_serato_btn"), self._update_serato_database)
            self._fs_menu.addAction(tr("edit_replace_btn"), self._editing_replace)
            self._fs_menu.addAction(tr("edit_copy_list_btn"), self._editing_copy_list)
            self._fs_menu.addSeparator()
            self._fs_menu.addAction(tr("btn_find_diff"), self._find_differences)
            self._fs_menu.addAction(tr("btn_settings"), self._open_settings)

    def _update_scan_button_text(self):
        if self.library_tracks:
            self.btn_scan.setText(tr("btn_rescan_library"))
        else:
            self.btn_scan.setText(tr("btn_scan_library"))

    def _refresh_library_status(self):
        fs = self.config.get("font_size", 11)
        p = ui_theme.palette()
        badge_base = (
            f"border-radius: 6px; padding: 4px 10px; font-weight: bold;"
            f" font-size: {fs}px; background: {p['panel_alt']};"
            f" border: 1px solid {p['border']};"
        )
        if self._scan_worker and self._scan_worker.isRunning():
            self.library_status.setText(tr("library_scanning"))
            self.library_status.setStyleSheet(badge_base + f" color: {p['accent']};")
            return
        if not self.library_tracks:
            self.library_status.setText(tr("library_not_loaded"))
            self.library_status.setStyleSheet(badge_base + f" color: {p['text_muted']};")
            self.library_status.setToolTip("")
            return
        if self._library_cache_loaded:
            self.library_status.setText(tr("library_cache", count=len(self.library_tracks)))
            self.library_status.setToolTip(tr("library_cache_tt"))
        else:
            self.library_status.setText(tr("library_loaded", count=len(self.library_tracks)))
            self.library_status.setToolTip("")
        self.library_status.setStyleSheet(badge_base + f" color: {p['success']};")

    def _retranslate_ui(self):
        """Refresh all visible UI strings after a language change."""
        self.setWindowTitle(branding.window_title())
        self._lbl_tagline.setText(tr("app_tagline"))
        self._btn_pro.setText(tr("btn_pro_upgrade"))
        set_button_alt(self._btn_pro, "btn_pro_upgrade_tt")
        self.grp_config.setTitle(tr("grp_config"))
        self.grp_tools.setTitle(tr("grp_tools"))
        self._lbl_music_folder.setText(tr("lbl_music_folder"))
        self.music_folder_input.setPlaceholderText(tr("ph_music_folder"))
        self.btn_browse.setText(tr("btn_browse"))
        set_button_alt(self.btn_browse, "btn_browse_tt")
        self._update_scan_button_text()
        set_button_alt(self.btn_scan, "btn_scan_tt")
        self._btn_clean_library.setText(tr("btn_clean_library"))
        set_button_alt(self._btn_clean_library, "btn_clean_library_tt")
        self._btn_find_diff.setText(tr("btn_find_diff"))
        set_button_alt(self._btn_find_diff, "btn_find_diff_tt")
        self._btn_duplicates.setText(tr("btn_duplicates"))
        set_button_alt(self._btn_duplicates, "btn_duplicates_tt")
        self._btn_duplicates_adv.setText(tr("btn_duplicates_advanced"))
        set_button_alt(self._btn_duplicates_adv, "btn_duplicates_advanced_tt")
        if hasattr(self, "_chk_dup_versioned"):
            self._chk_dup_versioned.setText(tr("dup_adv_show_versioned"))
            self._chk_dup_versioned.setToolTip(tr("dup_adv_show_versioned_tt"))
        self._btn_wizard.setText(tr("btn_wizard"))
        set_button_alt(self._btn_wizard, "btn_wizard_tt")
        self._btn_settings.setText(tr("btn_settings"))
        set_button_alt(self._btn_settings, "btn_settings_tt")
        self._btn_serato.setText(tr("btn_serato_folder"))
        set_button_alt(self._btn_serato, "btn_serato_folder_tt")
        self._lbl_crate_name.setText(tr("lbl_crate_name"))
        self._btn_feedback.setText(tr("btn_feedback"))
        set_button_alt(self._btn_feedback, "btn_feedback_tt")
        self._btn_website.setText(tr("btn_website"))
        set_button_alt(self._btn_website, "btn_website_tt")
        self._lbl_footer_brand.setText(tr("footer_brand", vendor=branding.APP_VENDOR))
        self._btn_open_log.setText(tr("btn_open_log"))
        set_button_alt(self._btn_open_log, "btn_open_log_tt", path=self._log_path)
        self._btn_algo_doc.setText(tr("btn_algo_doc"))
        set_button_alt(self._btn_algo_doc, "btn_algo_doc_tt")
        self._btn_load_playlist.setText(tr("btn_load_file"))
        set_button_alt(self._btn_load_playlist, "btn_load_file_tt")
        self._btn_clear_playlist.setText(tr("btn_clear"))
        set_button_alt(self._btn_clear_playlist, "btn_clear_tt")
        self._btn_import_url.setText(tr("btn_import_url"))
        set_button_alt(self._btn_import_url, "btn_import_url_tt")
        self._btn_format_guide.setText(tr("btn_format_guide"))
        set_button_alt(self._btn_format_guide, "btn_format_guide_tt")
        self.btn_match.setText(tr("btn_match"))
        set_button_alt(self.btn_match, "btn_match_tt")
        self._lbl_min_pct.setText(tr("lbl_min_score"))
        self.score_threshold_combo.setToolTip(tr("score_threshold_tt"))
        if hasattr(self, "_lbl_select_group"):
            self._lbl_select_group.setText(tr("grp_select_by_score"))
        self._update_select_all_button_label()
        self.btn_desel.setText(tr("btn_deselect"))
        set_button_alt(self.btn_desel, "btn_deselect_tt")
        self.btn_inv.setText(tr("btn_invert"))
        set_button_alt(self.btn_inv, "btn_invert_tt")
        self.btn_copy.setText(tr("btn_copy_table"))
        set_button_alt(self.btn_copy, "btn_copy_table_tt")
        self.btn_copy_last.setText(tr("btn_copy_last"))
        set_button_alt(self.btn_copy_last, "btn_copy_last_tt")
        self.btn_create_crate.setText(tr("btn_create_crate"))
        set_button_alt(self.btn_create_crate, "btn_create_crate_tt")
        self.btn_create_crate_clean.setText(tr("btn_create_crate_clean"))
        set_button_alt(self.btn_create_crate_clean, "btn_create_crate_clean_tt")
        self.btn_save_missing.setText(tr("btn_save_missing"))
        set_button_alt(self.btn_save_missing, "btn_save_missing_tt")
        if hasattr(self, "_btn_results_fs"):
            self._update_fs_button_labels()
        if hasattr(self, "_fs_menu_btn"):
            self._fs_menu_btn.setText(tr("btn_fs_menu"))
        self.tabs.setTabText(0, tr("tab_playlist"))
        self.tabs.setTabToolTip(0, tr("tab_playlist_tt"))
        self.tabs.setTabText(1, tr("tab_results"))
        self.tabs.setTabToolTip(1, tr("tab_results_tt"))
        self.tabs.setTabText(2, tr("tab_editing"))
        self.tabs.setTabToolTip(2, tr("tab_editing_tt"))
        # Library Search tab — re-translate its label + tooltip + search bar.
        for i in range(self.tabs.count()):
            if self.tabs.tabText(i) in (tr("tab_search"), "Library Search", "Ricerca Libreria") \
                    or getattr(self.tabs.widget(i), "_is_search_tab", False):
                self.tabs.setTabText(i, tr("tab_search"))
                self.tabs.setTabToolTip(i, tr("tab_search_tt"))
                break
        if hasattr(self, "search_input"):
            self.search_input.setPlaceholderText(tr("search_ph"))
        if hasattr(self, "btn_search"):
            self.btn_search.setText(tr("search_btn"))
            set_button_alt(self.btn_search, "search_btn_tt")
        if hasattr(self, "search_table"):
            self.search_table.setHorizontalHeaderLabels(self._editing_headers())
        self.results_table.retranslate_headers()
        if self.match_results:
            self.results_table.retranslate_content()
        if hasattr(self, "editing_table"):
            self.editing_table.setHorizontalHeaderLabels(self._editing_headers())
            self._btn_edit_search.setText(tr("edit_search_btn"))
            self._btn_edit_replace.setText(tr("edit_replace_btn"))
            set_button_alt(self._btn_edit_replace, "edit_replace_btn_tt")
            self._btn_edit_copy.setText(tr("edit_copy_list_btn"))
            set_button_alt(self._btn_edit_copy, "edit_copy_list_btn_tt")
            self._btn_edit_save_all.setText(tr("edit_save_all_btn"))
            set_button_alt(self._btn_edit_save_all, "edit_save_all_btn_tt")
            self._btn_update_serato.setText(tr("edit_update_serato_btn"))
            set_button_alt(self._btn_update_serato, "edit_update_serato_tt")
            if self.editing_table.rowCount() == 0:
                self.editing_status.setText(tr("edit_status_empty"))
            else:
                self.editing_status.setText(
                    tr("edit_status_count", count=self.editing_table.rowCount())
                )
        self.playlist_input.setPlaceholderText(tr("ph_playlist_input"))
        if hasattr(self, "_rl_row1"):
            self._rebuild_results_toolbar(self.config.get("font_size", 11))
        self._update_font_scaled_widgets(self.config.get("font_size", 11))
        self._fit_toolbar_buttons()
        self._update_serato_label()
        self._refresh_library_status()
        self._refresh_stats()
        if not self.match_results and not self.library_tracks:
            self.statusBar().showMessage(tr("status_ready"))

    def _build_config_group(self) -> QGroupBox:
        """Step 1 — music library: folder path, browse, scan, status."""
        group = QGroupBox(tr("grp_config"))
        self.grp_config = group
        layout = QHBoxLayout(group)

        self._lbl_music_folder = QLabel(tr("lbl_music_folder"))
        layout.addWidget(self._lbl_music_folder)
        self.music_folder_input = QLineEdit(self.config.get("music_folder", ""))
        self.music_folder_input.setPlaceholderText(tr("ph_music_folder"))
        layout.addWidget(self.music_folder_input, stretch=1)

        self.btn_browse = QPushButton(tr("btn_browse"))
        set_button_alt(self.btn_browse, "btn_browse_tt")
        self.btn_browse.clicked.connect(self._browse_music_folder)
        layout.addWidget(self.btn_browse)

        btn_scan = QPushButton(tr("btn_scan_library"))
        btn_scan.setObjectName("primaryBtn")
        btn_scan.clicked.connect(self._scan_library)
        set_button_alt(btn_scan, "btn_scan_tt")
        layout.addWidget(btn_scan)
        self.btn_scan = btn_scan

        self.library_status = QLabel(tr("library_not_loaded"))
        self.library_status.setObjectName("statusBadge")
        layout.addWidget(self.library_status)

        return group

    def _build_tools_group(self) -> QGroupBox:
        """Library maintenance (row 1) + Serato export config (row 2)."""
        group = QGroupBox(tr("grp_tools"))
        self.grp_tools = group
        outer = QVBoxLayout(group)
        outer.setSpacing(8)

        maint_w = QWidget()
        maint_w.setObjectName("toolSection")
        row1 = QHBoxLayout(maint_w)
        row1.setContentsMargins(10, 6, 10, 6)
        lbl_maint = QLabel(tr("tools_section_maint"))
        lbl_maint.setObjectName("sectionLabel")
        row1.addWidget(lbl_maint)
        row1.addWidget(_vline())

        self._btn_clean_library = QPushButton(tr("btn_clean_library"))
        self._btn_clean_library.setObjectName("guideBtn")
        set_button_alt(self._btn_clean_library, "btn_clean_library_tt")
        self._btn_clean_library.clicked.connect(self._clean_library)
        row1.addWidget(self._btn_clean_library)

        self._btn_find_diff = QPushButton(tr("btn_find_diff"))
        self._btn_find_diff.setObjectName("guideBtn")
        set_button_alt(self._btn_find_diff, "btn_find_diff_tt")
        self._btn_find_diff.clicked.connect(self._find_differences)
        row1.addWidget(self._btn_find_diff)

        self._btn_duplicates = QPushButton(tr("btn_duplicates"))
        self._btn_duplicates.setObjectName("guideBtn")
        set_button_alt(self._btn_duplicates, "btn_duplicates_tt")
        self._btn_duplicates.clicked.connect(self._find_duplicates)
        row1.addWidget(self._btn_duplicates)

        self._btn_duplicates_adv = QPushButton(tr("btn_duplicates_advanced"))
        self._btn_duplicates_adv.setObjectName("guideBtn")
        set_button_alt(self._btn_duplicates_adv, "btn_duplicates_advanced_tt")
        self._btn_duplicates_adv.clicked.connect(self._find_advanced_duplicates)
        row1.addWidget(self._btn_duplicates_adv)
        # NOTE: the versioned filter + sort controls now live in the EDITING
        # tab toolbar (_build_editing_tab) so they stay visible in fullscreen
        # too (the tools panel is hidden in fullscreen). They were a checkbox
        # here before; now they are a 3-option dropdown + sort dropdown there.
        row1.addStretch()
        outer.addWidget(maint_w)

        serato_w = QWidget()
        serato_w.setObjectName("toolSection")
        row2 = QHBoxLayout(serato_w)
        row2.setContentsMargins(10, 6, 10, 6)
        lbl_serato = QLabel(tr("tools_section_serato"))
        lbl_serato.setObjectName("sectionLabel")
        row2.addWidget(lbl_serato)
        row2.addWidget(_vline())

        self.serato_label = QLabel(tr("serato_not_detected"))
        self.serato_label.setStyleSheet("font-style: italic;")
        row2.addWidget(self.serato_label)

        self._btn_serato = QPushButton(tr("btn_serato_folder"))
        set_button_alt(self._btn_serato, "btn_serato_folder_tt")
        self._btn_serato.clicked.connect(self._browse_serato_folder)
        row2.addWidget(self._btn_serato)

        self._lbl_crate_name = QLabel(tr("lbl_crate_name"))
        row2.addWidget(self._lbl_crate_name)
        self.crate_name_input = QLineEdit("Evento_" + datetime.now().strftime("%Y-%m-%d"))
        self.crate_name_input.setMinimumWidth(180)
        self.crate_name_input.setMaximumWidth(280)
        row2.addWidget(self.crate_name_input)
        row2.addStretch()
        outer.addWidget(serato_w)

        return group

    def _build_tab_widget(self) -> QTabWidget:
        tabs = QTabWidget()
        tabs.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))

        # --- Playlist tab ---
        playlist_tab = QWidget()
        pl_layout = QVBoxLayout(playlist_tab)
        pl_layout.setContentsMargins(6, 6, 6, 6)

        pl_toolbar = QHBoxLayout()

        self._btn_import_url = QPushButton(tr("btn_import_url"))
        self._btn_import_url.setObjectName("importBtn")
        set_button_alt(self._btn_import_url, "btn_import_url_tt")
        self._btn_import_url.clicked.connect(self._import_from_url)
        pl_toolbar.addWidget(self._btn_import_url)

        self._btn_load_playlist = QPushButton(tr("btn_load_file"))
        set_button_alt(self._btn_load_playlist, "btn_load_file_tt")
        self._btn_load_playlist.clicked.connect(self._load_playlist_file)
        pl_toolbar.addWidget(self._btn_load_playlist)

        pl_toolbar.addWidget(_vline())

        self._btn_format_guide = QPushButton(tr("btn_format_guide"))
        self._btn_format_guide.setObjectName("guideBtn")
        set_button_alt(self._btn_format_guide, "btn_format_guide_tt")
        self._btn_format_guide.clicked.connect(self._show_format_guide)
        pl_toolbar.addWidget(self._btn_format_guide)

        pl_toolbar.addStretch()

        self._btn_clear_playlist = QPushButton(tr("btn_clear"))
        set_button_alt(self._btn_clear_playlist, "btn_clear_tt")
        self._btn_clear_playlist.clicked.connect(self._clear_playlist)
        pl_toolbar.addWidget(self._btn_clear_playlist)
        pl_layout.addLayout(pl_toolbar)

        self.playlist_input = DropTextEdit()
        self.playlist_input.setMinimumHeight(200)
        pl_layout.addWidget(self.playlist_input, stretch=1)

        match_row = QHBoxLayout()
        self.btn_match = QPushButton(tr("btn_match"))
        set_button_alt(self.btn_match, "btn_match_tt")
        self.btn_match.setObjectName("primaryBtn")
        self.btn_match.clicked.connect(self._run_matching)
        self.btn_match.setEnabled(False)
        match_row.addWidget(self.btn_match)

        self.match_progress = QProgressBar()
        self.match_progress.setVisible(False)
        match_row.addWidget(self.match_progress)

        # Live row counter — shows how many non-empty lines are in the
        # playlist_input box, so the user gets immediate feedback that an
        # import (or manual paste) landed the expected number of tracks
        # (e.g. 125 vs a truncated 100). Updates on every textChanged.
        self._playlist_row_counter = QLabel(tr("playlist_row_count_empty"))
        self._playlist_row_counter.setStyleSheet(
            "color: #1e8449; font-size: 11px; font-weight: bold;"
            " padding: 2px 10px;"
        )
        match_row.addWidget(self._playlist_row_counter)

        match_row.addStretch()
        pl_layout.addLayout(match_row)

        # Update the counter live as the user types / pastes / imports.
        self.playlist_input.textChanged.connect(self._update_playlist_row_count)
        self._update_playlist_row_count()

        _i = tabs.addTab(playlist_tab, tr("tab_playlist"))
        tabs.setTabToolTip(_i, tr("tab_playlist_tt"))

        # --- Results tab ---
        results_tab = QWidget()
        rl_layout = QVBoxLayout(results_tab)
        rl_layout.setContentsMargins(6, 6, 6, 6)

        # Adaptive toolbar: 1 row (small/normal fonts) or 2 rows (large fonts)
        self._rl_toolbar_container = QWidget()
        _rl_outer = QVBoxLayout(self._rl_toolbar_container)
        _rl_outer.setContentsMargins(0, 0, 0, 0)
        _rl_outer.setSpacing(2)

        self._rl_row1_widget = QWidget()
        self._rl_row1 = QHBoxLayout(self._rl_row1_widget)
        self._rl_row1.setContentsMargins(0, 0, 0, 0)

        self._rl_row2_widget = QWidget()
        self._rl_row2 = QHBoxLayout(self._rl_row2_widget)
        self._rl_row2.setContentsMargins(0, 0, 0, 0)

        self._rl_row3_widget = QWidget()
        self._rl_row3 = QHBoxLayout(self._rl_row3_widget)
        self._rl_row3.setContentsMargins(0, 0, 0, 0)

        _rl_outer.addWidget(self._rl_row1_widget)
        _rl_outer.addWidget(self._rl_row2_widget)
        _rl_outer.addWidget(self._rl_row3_widget)
        rl_layout.addWidget(self._rl_toolbar_container)

        # Create toolbar widgets (parents assigned when added to row layouts)
        self._btn_results_fs = QPushButton(tr("btn_fullscreen"))
        set_button_alt(self._btn_results_fs, "btn_fullscreen_tt")
        self._btn_results_fs.clicked.connect(lambda: self._toggle_tab_fullscreen(1))

        self.result_stats = QLabel("")
        self.result_stats.setStyleSheet("font-weight: bold; color: #2c3e50; font-size: 11px;")

        self._lbl_min_pct = QLabel(tr("lbl_min_score"))
        self.score_threshold_combo = QComboBox()
        self.score_threshold_combo.addItems(["0%", "30%", "50%", "60%", "70%", "80%", "90%"])
        self.score_threshold_combo.setCurrentText("50%")
        self.score_threshold_combo.setMaximumWidth(65)
        self.score_threshold_combo.setToolTip(tr("score_threshold_tt"))
        self.score_threshold_combo.currentTextChanged.connect(self._update_select_all_button_label)

        self.btn_sel_all = QPushButton("")
        self.btn_sel_all.setObjectName("selectAllBtn")
        self.btn_sel_all.clicked.connect(self._on_select_all)
        self.btn_sel_all.setEnabled(False)
        self._update_select_all_button_label(self.score_threshold_combo.currentText())

        self._select_threshold_group = QFrame()
        self._select_threshold_group.setObjectName("selectThresholdGroup")
        sg_lay = QHBoxLayout(self._select_threshold_group)
        sg_lay.setContentsMargins(8, 4, 8, 4)
        sg_lay.setSpacing(6)
        self._lbl_select_group = QLabel(tr("grp_select_by_score"))
        self._lbl_select_group.setObjectName("selectGroupTitle")
        self._lbl_select_arrow = QLabel("→")
        self._lbl_select_arrow.setObjectName("selectGroupArrow")
        sg_lay.addWidget(self._lbl_select_group)
        sg_lay.addWidget(self._lbl_min_pct)
        sg_lay.addWidget(self.score_threshold_combo)
        sg_lay.addWidget(self._lbl_select_arrow)
        sg_lay.addWidget(self.btn_sel_all)

        for text_key, slot, attr, tt_key in [
            ("btn_deselect", self._on_deselect_all, "btn_desel", "btn_deselect_tt"),
            ("btn_invert", self._on_invert_selection, "btn_inv", "btn_invert_tt"),
        ]:
            btn = QPushButton(tr(text_key))
            set_button_alt(btn, tt_key)
            btn.clicked.connect(slot)
            btn.setEnabled(False)
            setattr(self, attr, btn)

        self._rl_sep2 = QFrame()
        self._rl_sep2.setFrameShape(QFrame.Shape.VLine)
        self._rl_sep2.setStyleSheet("color: #bdc3c7;")

        self.btn_copy = QPushButton(tr("btn_copy_table"))
        set_button_alt(self.btn_copy, "btn_copy_table_tt")
        self.btn_copy.setObjectName("copyBtn")
        self.btn_copy.clicked.connect(self._on_copy)
        self.btn_copy.setEnabled(False)

        self.btn_copy_last = QPushButton(tr("btn_copy_last"))
        set_button_alt(self.btn_copy_last, "btn_copy_last_tt")
        self.btn_copy_last.setObjectName("copyBtn")
        self.btn_copy_last.clicked.connect(self._on_copy_last)
        self.btn_copy_last.setEnabled(False)

        self._rl_sep3 = QFrame()
        self._rl_sep3.setFrameShape(QFrame.Shape.VLine)
        self._rl_sep3.setStyleSheet("color: #bdc3c7;")

        self.btn_create_crate = QPushButton(tr("btn_create_crate"))
        set_button_alt(self.btn_create_crate, "btn_create_crate_tt")
        self.btn_create_crate.setObjectName("successBtn")
        self.btn_create_crate.clicked.connect(self._create_crate)
        self.btn_create_crate.setEnabled(False)

        self.btn_create_crate_clean = QPushButton(tr("btn_create_crate_clean"))
        set_button_alt(self.btn_create_crate_clean, "btn_create_crate_clean_tt")
        self.btn_create_crate_clean.setObjectName("successBtn")
        self.btn_create_crate_clean.clicked.connect(self._create_crate_and_clean)
        self.btn_create_crate_clean.setEnabled(False)

        self.btn_save_missing = QPushButton(tr("btn_save_missing"))
        set_button_alt(self.btn_save_missing, "btn_save_missing_tt")
        self.btn_save_missing.clicked.connect(self._save_missing)
        self.btn_save_missing.setEnabled(False)

        self._rebuild_results_toolbar(self.config.get("font_size", 11))

        self.results_table = ResultsTable(title_locks=self._title_locks, main_window=self)
        self.results_table.selection_changed_signal.connect(self._on_table_selection_changed)
        self.results_table.lock_changed_signal.connect(self._on_lock_changed)
        rl_layout.addWidget(self.results_table, stretch=1)

        _i = tabs.addTab(results_tab, tr("tab_results"))
        tabs.setTabToolTip(_i, tr("tab_results_tt"))
        tabs.setTabEnabled(1, False)

        # --- Editing tab (library cleanup) ---
        _i = tabs.addTab(self._build_editing_tab(), tr("tab_editing"))
        tabs.setTabToolTip(_i, tr("tab_editing_tt"))
        tabs.setTabEnabled(2, False)

        # --- Library Search tab (search the whole library by title/artist) ---
        # Shares the SAME editing column layout + auto-save / Hide / Delete /
        # Player behaviours as the flat Editing table and the Advanced
        # Duplicates accordion group tables (a separate widget so it doesn't
        # interfere with the Editing tab's stack).
        self._search_row_tracks = []
        search_tab = QWidget()
        # Mark this widget so the retranslate loop can find it by identity (the
        # tab label is translated, so we can't rely on tabText() alone).
        search_tab._is_search_tab = True
        sl_layout = QVBoxLayout(search_tab)
        sl_layout.setContentsMargins(6, 6, 6, 6)

        # Search bar: input + button (Enter in the input also runs the search).
        search_bar = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(tr("search_ph"))
        self.search_input.returnPressed.connect(self._run_library_search)
        search_bar.addWidget(self.search_input, stretch=1)
        self.btn_search = QPushButton(tr("search_btn"))
        set_button_alt(self.btn_search, "search_btn_tt")
        self.btn_search.setObjectName("primaryBtn")
        self.btn_search.clicked.connect(self._run_library_search)
        search_bar.addWidget(self.btn_search)
        sl_layout.addLayout(search_bar)

        # Status label: shows the match count (or an error / hint message).
        self.search_status = QLabel("")
        self.search_status.setStyleSheet("color: #7f8c8d; font-weight: bold;")
        sl_layout.addWidget(self.search_status)

        # Search results table — same column layout + editing behaviours as the
        # flat editing table (auto-save on Enter, Hide, Delete, Player, column
        # sort, column drag-reorder, shared column widths/order).
        self.search_table = QTableWidget()
        self.search_table.setColumnCount(E_NUM_COLS)
        self.search_table.setHorizontalHeaderLabels(MainWindow._editing_headers())
        self.search_table.verticalHeader().setVisible(False)
        self.search_table.setEditTriggers(
            QTableWidget.EditTrigger.DoubleClicked
            | QTableWidget.EditTrigger.EditKeyPressed
            | QTableWidget.EditTrigger.AnyKeyPressed
        )
        self.search_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.search_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectItems)
        gh = self.search_table.horizontalHeader()
        for c in range(E_NUM_COLS):
            gh.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
        gh.setStretchLastSection(False)
        gh.setSectionsMovable(True)
        gh.setSectionsClickable(True)
        gh.setSortIndicatorShown(True)
        gh.sectionClicked.connect(lambda col: self._sort_editing_table(self.search_table, col))
        # Auto-save: same itemChanged handler as the editing table — it
        # resolves the right track list via the table that owns the item.
        self.search_table.itemChanged.connect(self._on_editing_cell_changed)

        # Default column widths (matches the editing table defaults; any saved
        # column layout is applied on top via _apply_editing_layout below).
        for col, w in [(E_COL_FILE, 200), (E_COL_TITLE, 230), (E_COL_ARTIST, 170),
                       (E_COL_ALBUM, 170), (E_COL_GENRE, 130), (E_COL_BPM, 60),
                       (E_COL_LABEL, 120), (E_COL_COMMENT, 150), (E_COL_HOTCUE, 70),
                       (E_COL_LOCATION, 260), (E_COL_ACTION, 90), (E_COL_DELETE, 100),
                       (E_COL_PLAYER, 141)]:
            self.search_table.setColumnWidth(col, w)

        # Restore the shared column order + widths (same layout as the editing
        # table and every Advanced Duplicates accordion group table).
        self._restoring_editing_cols = True
        try:
            self._apply_editing_layout(self.search_table)
        finally:
            self._restoring_editing_cols = False
        # Propagate column moves/resizes from this table to all the others
        # (and vice versa) so the column layout stays in sync across tables.
        gh.sectionResized.connect(lambda *_, t=self.search_table: self._schedule_save_editing_columns(t))
        gh.sectionMoved.connect(lambda *_, t=self.search_table: self._schedule_save_editing_columns(t))
        # Make _sort_editing_table's track-collection logic find this table's
        # tracks (it reads table._row_tracks_list first, falling back to the
        # global self._row_tracks / accordion group data). Updated on every
        # search so the sort key sees the current matches.
        self.search_table._row_tracks_list = []

        sl_layout.addWidget(self.search_table, stretch=1)

        _si = tabs.addTab(search_tab, tr("tab_search"))
        tabs.setTabToolTip(_si, tr("tab_search_tt"))
        tabs.setTabEnabled(_si, False)

        return tabs

    def _build_editing_tab(self) -> QWidget:
        editing_tab = QWidget()
        ed_layout = QVBoxLayout(editing_tab)
        ed_layout.setContentsMargins(6, 6, 6, 6)

        top = QHBoxLayout()

        self._btn_editing_fs = QPushButton(tr("btn_fullscreen"))
        set_button_alt(self._btn_editing_fs, "btn_fullscreen_tt")
        self._btn_editing_fs.clicked.connect(lambda: self._toggle_tab_fullscreen(2))
        top.addWidget(self._btn_editing_fs)

        top.addWidget(_vline())

        self._btn_edit_search = QPushButton(tr("edit_search_btn"))
        self._btn_edit_search.setObjectName("primaryBtn")
        self._btn_edit_search.clicked.connect(self._clean_library)
        top.addWidget(self._btn_edit_search)

        self._btn_edit_replace = QPushButton(tr("edit_replace_btn"))
        set_button_alt(self._btn_edit_replace, "edit_replace_btn_tt")
        self._btn_edit_replace.clicked.connect(self._editing_replace)
        self._btn_edit_replace.setEnabled(False)
        top.addWidget(self._btn_edit_replace)

        self._btn_edit_copy = QPushButton(tr("edit_copy_list_btn"))
        self._btn_edit_copy.setObjectName("copyBtn")
        set_button_alt(self._btn_edit_copy, "edit_copy_list_btn_tt")
        self._btn_edit_copy.clicked.connect(self._editing_copy_list)
        self._btn_edit_copy.setEnabled(False)
        top.addWidget(self._btn_edit_copy)

        self._btn_edit_save_all = QPushButton(tr("edit_save_all_btn"))
        self._btn_edit_save_all.setObjectName("successBtn")
        set_button_alt(self._btn_edit_save_all, "edit_save_all_btn_tt")
        self._btn_edit_save_all.clicked.connect(self._editing_save_all)
        self._btn_edit_save_all.setEnabled(False)
        top.addWidget(self._btn_edit_save_all)

        self._btn_update_serato = QPushButton(tr("edit_update_serato_btn"))
        set_button_alt(self._btn_update_serato, "edit_update_serato_tt")
        self._btn_update_serato.clicked.connect(self._update_serato_database)
        self._btn_update_serato.setEnabled(False)
        top.addWidget(self._btn_update_serato)

        self.editing_status = QLabel(tr("edit_status_empty"))
        self.editing_status.setStyleSheet("color: #7f8c8d; font-weight: bold;")
        top.addWidget(self.editing_status)
        top.addStretch()

        # --- Advanced-Duplicates controls (always visible: normal + fullscreen) ---
        # The versioned filter (was a checkbox in the tools panel, hidden in
        # fullscreen) + the accordion sort + a "how to version" guide button.
        # All three live HERE in the editing toolbar so they are reachable in
        # both normal and fullscreen mode.
        top.addWidget(_vline())

        lbl_ver = QLabel(tr("dup_adv_filter_label"))
        lbl_ver.setStyleSheet("color: #7f8c8d; font-weight: bold;")
        top.addWidget(lbl_ver)
        self._cmb_dup_versioned = QComboBox()
        self._cmb_dup_versioned.setToolTip(tr("dup_adv_filter_tt"))
        # Index 0 = non-versioned (default), 1 = all, 2 = versioned-only.
        self._cmb_dup_versioned.addItem(tr("dup_adv_filter_non_versioned"), "non_versioned")
        self._cmb_dup_versioned.addItem(tr("dup_adv_filter_all"), "all")
        self._cmb_dup_versioned.addItem(tr("dup_adv_filter_versioned_only"), "versioned")
        # Migrate the old bool config key -> new string key.
        _vf = self.config.get("dup_adv_filter")
        if _vf not in ("non_versioned", "all", "versioned"):
            _vf = "all" if self.config.get("dup_adv_show_versioned", False) else "non_versioned"
            self.config["dup_adv_filter"] = _vf
        self._cmb_dup_versioned.setCurrentIndex(
            {"non_versioned": 0, "all": 1, "versioned": 2}.get(_vf, 0))
        self._cmb_dup_versioned.currentIndexChanged.connect(self._on_dup_versioned_filter_changed)
        top.addWidget(self._cmb_dup_versioned)

        lbl_sort = QLabel(tr("dup_adv_sort_label"))
        lbl_sort.setStyleSheet("color: #7f8c8d; font-weight: bold;")
        top.addWidget(lbl_sort)
        self._cmb_dup_sort = QComboBox()
        self._cmb_dup_sort.setToolTip(tr("dup_adv_sort_tt"))
        self._cmb_dup_sort.addItem(tr("dup_adv_sort_az"), True)   # ascending
        self._cmb_dup_sort.addItem(tr("dup_adv_sort_za"), False)  # descending
        self._cmb_dup_sort.currentIndexChanged.connect(self._on_dup_sort_changed)
        top.addWidget(self._cmb_dup_sort)

        self._btn_dup_guide = QPushButton(tr("dup_adv_guide_btn"))
        set_button_alt(self._btn_dup_guide, "dup_adv_guide_btn_tt")
        self._btn_dup_guide.clicked.connect(self._open_versioned_guide)
        top.addWidget(self._btn_dup_guide)

        ed_layout.addLayout(top)

        note = QLabel(tr("edit_serato_note"))
        note.setWordWrap(True)
        note.setStyleSheet("color: #7f8c8d; font-size: 10px; font-style: italic;")
        ed_layout.addWidget(note)

        self.editing_table = QTableWidget()
        self.editing_table.setColumnCount(len(self._editing_headers()))
        self.editing_table.setHorizontalHeaderLabels(self._editing_headers())
        self.editing_table.verticalHeader().setVisible(False)
        # Edit only on double-click / typing — never on hover.
        self.editing_table.setEditTriggers(
            QTableWidget.EditTrigger.DoubleClicked
            | QTableWidget.EditTrigger.EditKeyPressed
            | QTableWidget.EditTrigger.AnyKeyPressed
        )
        self.editing_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.editing_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectItems)
        hh = self.editing_table.horizontalHeader()
        for c in range(E_NUM_COLS):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
        hh.setStretchLastSection(False)
        hh.setSectionsClickable(True)
        hh.setSectionsMovable(True)   # allow drag-reorder of columns
        hh.setSortIndicatorShown(True)
        hh.sectionClicked.connect(self._sort_editing)
        self.editing_table.setColumnWidth(E_COL_FILE, 200)
        self.editing_table.setColumnWidth(E_COL_TITLE, 230)
        self.editing_table.setColumnWidth(E_COL_ARTIST, 170)
        self.editing_table.setColumnWidth(E_COL_ALBUM, 170)
        self.editing_table.setColumnWidth(E_COL_GENRE, 130)
        self.editing_table.setColumnWidth(E_COL_BPM, 60)
        self.editing_table.setColumnWidth(E_COL_LABEL, 120)
        self.editing_table.setColumnWidth(E_COL_COMMENT, 150)
        self.editing_table.setColumnWidth(E_COL_HOTCUE, 70)
        self.editing_table.setColumnWidth(E_COL_LOCATION, 260)
        self.editing_table.setColumnWidth(E_COL_ACTION, 90)
        self.editing_table.setColumnWidth(E_COL_DELETE, 100)
        self.editing_table.setColumnWidth(E_COL_PLAYER, 141)
        self._editing_sort = (None, True)

        # Restore saved column order + widths (shared across the flat editing
        # table and every Advanced-Duplicates accordion group table).
        self._restoring_editing_cols = True
        try:
            self._apply_editing_layout(self.editing_table)
        finally:
            self._restoring_editing_cols = False
        # Debounced save on resize / move — same pattern as the Results table.
        self._editing_cols_timer = QTimer(self)
        self._editing_cols_timer.setSingleShot(True)
        self._editing_cols_timer.timeout.connect(self._on_editing_cols_changed)
        hh.sectionResized.connect(lambda *_, t=self.editing_table: self._schedule_save_editing_columns(t))
        hh.sectionMoved.connect(lambda *_, t=self.editing_table: self._schedule_save_editing_columns(t))
        # Auto-save: when a user edits a cell and presses Enter, save
        # automatically (no Save button needed).
        self.editing_table.itemChanged.connect(self._on_editing_cell_changed)

        # Stacked container: page 0 = the flat editing table (used by Easy
        # Duplicates / Clean Library / Find Differences); page 1 = the Advanced
        # Duplicates accordion (one collapsible group per fuzzy title cluster).
        self._editing_stack = QStackedWidget()
        self._editing_stack.addWidget(self.editing_table)          # page 0
        self._dup_accordion_scroll = QScrollArea()
        self._dup_accordion_scroll.setWidgetResizable(True)
        self._dup_accordion_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._dup_accordion_container = QWidget()
        self._dup_accordion_vlayout = QVBoxLayout(self._dup_accordion_container)
        self._dup_accordion_vlayout.setContentsMargins(0, 0, 0, 0)
        self._dup_accordion_vlayout.setSpacing(6)
        self._dup_accordion_vlayout.addStretch()  # groups inserted above the stretch
        self._dup_accordion_scroll.setWidget(self._dup_accordion_container)
        self._editing_stack.addWidget(self._dup_accordion_scroll)  # page 1
        self._editing_stack.setCurrentIndex(0)
        ed_layout.addWidget(self._editing_stack, stretch=1)

        return editing_tab

    @staticmethod
    def _editing_headers() -> list:
        return [
            tr("edit_col_file"),
            tr("edit_col_title"),
            tr("edit_col_artist"),
            tr("edit_col_album"),
            tr("edit_col_genre"),
            tr("edit_col_bpm"),
            tr("edit_col_label"),
            tr("edit_col_comment"),
            tr("edit_col_hotcue"),
            tr("edit_col_location"),
            tr("edit_col_action"),
            tr("edit_col_delete"),
            tr("edit_col_player"),
        ]

    def _all_editing_tables(self):
        """All QTableWidgets that share the editing column layout: the flat
        editing table + the Library Search table + every Advanced-Duplicates
        accordion group table.

        Filters out any table whose underlying C++ object has been destroyed
        (a Python ref can outlive the Qt widget after deleteLater)."""
        tables = []
        if hasattr(self, "editing_table"):
            tables.append(self.editing_table)
        if hasattr(self, "search_table"):
            tables.append(self.search_table)
        tables.extend(getattr(self, "_dup_group_tables", []))
        live = []
        for t in tables:
            try:
                _ = t.horizontalHeader()
                live.append(t)
            except Exception:
                continue  # destroyed — skip
        return live

    def _schedule_save_editing_columns(self, source=None, *_args):
        if getattr(self, "_restoring_editing_cols", False):
            return
        if source is not None:
            self._editing_cols_source = source
        if hasattr(self, "_editing_cols_timer"):
            self._editing_cols_timer.start(250)

    def _on_editing_cols_changed(self):
        """Timer callback: save the layout from the table that changed and
        propagate it to every other editing table so they stay in sync."""
        src = getattr(self, "_editing_cols_source", None)
        if src is None:
            src = self.editing_table if hasattr(self, "editing_table") else None
        if src is None:
            return
        # Guard: the source table may have been destroyed (e.g. an accordion
        # group was cleared/rebuilt after a delete + re-click). Accessing a
        # deleted C++ object raises RuntimeError in PySide6 -> skip silently.
        try:
            _ = src.horizontalHeader()
        except Exception:
            self._editing_cols_source = None
            return
        # Only act on tables that are still tracked (live).
        live = self._all_editing_tables()
        if src not in live:
            self._editing_cols_source = None
            return
        self._save_editing_layout_from(src)
        self._propagate_editing_layout(exclude=src)

    def _save_editing_layout_from(self, table):
        """Read the visual order + widths of the standard E_NUM_COLS columns
        from *table* and persist them to config."""
        if getattr(self, "_restoring_editing_cols", False):
            return
        header = table.horizontalHeader()
        order = [header.logicalIndex(v) for v in range(min(E_NUM_COLS, header.count()))]
        widths = {str(c): header.sectionSize(c)
                  for c in range(min(E_NUM_COLS, header.count()))}
        self.config["editing_table_columns"] = {"order": order, "widths": widths}
        try:
            save_config(self.config)
        except Exception:
            pass

    def _apply_editing_layout(self, table):
        """Apply the saved column order + widths (config) to *table*."""
        saved = self.config.get("editing_table_columns") or {}
        widths = saved.get("widths") or {}
        order = saved.get("order") or []
        header = table.horizontalHeader()
        n = min(E_NUM_COLS, header.count())
        for col_str, w in widths.items():
            try:
                col = int(col_str)
                if 0 <= col < n and int(w) > 10:
                    header.resizeSection(col, int(w))
            except (ValueError, TypeError):
                continue
        if order and len(order) >= n:
            self._restoring_editing_cols = True
            try:
                for target_visual, logical in enumerate(order[:n]):
                    if not (0 <= logical < header.count()):
                        continue
                    cur = header.visualIndex(logical)
                    if cur != target_visual:
                        header.moveSection(cur, target_visual)
            finally:
                self._restoring_editing_cols = False

    def _propagate_editing_layout(self, exclude):
        """Apply the saved layout to every editing table except *exclude* (the
        one the user just changed — it's already correct)."""
        if getattr(self, "_restoring_editing_cols", False):
            return
        self._restoring_editing_cols = True
        try:
            for t in self._all_editing_tables():
                if t is exclude:
                    continue
                self._apply_editing_layout(t)
        finally:
            self._restoring_editing_cols = False

    def _save_editing_column_layout(self):
        """Backward-compat wrapper (closeEvent) — save from the flat table."""
        if hasattr(self, "editing_table"):
            self._save_editing_layout_from(self.editing_table)

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------

    def _restore_settings(self):
        mf = self.config.get("music_folder", "")
        if mf and os.path.isdir(mf):
            self.music_folder_input.setText(mf)

    # ------------------------------------------------------------------
    # Theme & column visibility
    # ------------------------------------------------------------------

    def _apply_theme(self, theme: str):
        """Apply light or dark stylesheet to the whole application."""
        # ui_theme is the SINGLE source of truth for the dark flag — styles.py
        # score_to_bg_color and results_table row colours read ui_theme.is_dark().
        # (The old `global _DARK_THEME_ACTIVE` wrote to this module's namespace
        #  and never reached styles.py after the package split.)
        self._current_theme = theme
        ui_theme.set_dark_active(theme == "dark")
        font_size = self.config.get("font_size", 11)
        QApplication.instance().setStyleSheet(_make_stylesheet(theme, font_size))
        self._update_dynamic_label_fonts(font_size)
        if hasattr(self, "results_table"):
            self.results_table.apply_font_size(font_size)
        if hasattr(self, "library_status"):
            self._refresh_library_status()
        if hasattr(self, "serato_label"):
            self._update_serato_label()
        if hasattr(self, "_rl_row1"):
            self._rebuild_results_toolbar(font_size)
        self._update_font_scaled_widgets(font_size)
        if hasattr(self, "editing_status"):
            p = ui_theme.palette()
            self.editing_status.setStyleSheet(
                f"color: {p['text_muted']}; font-weight: bold;"
            )
        QTimer.singleShot(0, self._fit_toolbar_buttons)

    def _update_dynamic_label_fonts(self, font_size: int) -> None:
        """Refresh inline font-size on labels that use custom stylesheets."""
        small = max(8, font_size - 1)
        stats_color = "#e0e4ef" if ui_theme.is_dark() else "#2c3e50"
        self.result_stats.setStyleSheet(
            f"font-weight: bold; color: {stats_color}; font-size: {font_size}px;"
        )
        self._lbl_footer_brand.setStyleSheet(
            f"color: {ui_theme.palette()['footer_text']}; font-size: {small}px; font-weight: bold;"
        )

    def _fit_toolbar_buttons(self) -> None:
        """Apply chosen font size to toolbar buttons (never shrink below setting)."""
        font_size = self.config.get("font_size", 11)
        bold = font_size >= 17
        buttons = [
            self._btn_pro, self._btn_wizard, self._btn_settings,
            self.btn_browse, self.btn_scan, self._btn_clean_library,
            self._btn_find_diff, self._btn_duplicates,
            self._btn_serato, self._btn_feedback, self._btn_website,
            self._btn_open_log, self._btn_algo_doc,
            self._btn_results_fs, self._btn_editing_fs,
            self._btn_load_playlist,
            self._btn_clear_playlist, self._btn_import_url, self._btn_format_guide,
            self.btn_match, self.btn_sel_all, self.btn_desel, self.btn_inv,
            self.btn_copy, self.btn_copy_last, self.btn_create_crate,
            self.btn_create_crate_clean, self.btn_save_missing,
        ]
        for btn in buttons:
            if btn is not None:
                _apply_button_font(btn, font_size, bold=bold)

    def _update_font_scaled_widgets(self, font_size: int) -> None:
        """Widen combo boxes and labels that need extra room at large font sizes."""
        if hasattr(self, "score_threshold_combo"):
            self.score_threshold_combo.setMinimumWidth(max(65, font_size * 5))
            self.score_threshold_combo.setMaximumWidth(max(80, font_size * 6))
        if hasattr(self, "_select_threshold_group"):
            self._select_threshold_group.setSizePolicy(
                QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
            )

    def _rebuild_results_toolbar(self, font_size: int) -> None:
        """Redistribute toolbar: 1 row (≤11), 2 rows (12–14), 3 rows (≥15)."""
        for row in (self._rl_row1, self._rl_row2, self._rl_row3):
            while row.count():
                row.takeAt(0)

        if font_size <= 11:
            self._rl_row1.addWidget(self._btn_results_fs)
            self._rl_row1.addWidget(self.result_stats)
            self._rl_row1.addStretch()
            self._rl_row1.addWidget(self._select_threshold_group)
            self._rl_row1.addWidget(self.btn_desel)
            self._rl_row1.addWidget(self.btn_inv)
            self._rl_row1.addWidget(self._rl_sep2)
            self._rl_row1.addWidget(self.btn_copy)
            self._rl_row1.addWidget(self.btn_copy_last)
            self._rl_row1.addWidget(self._rl_sep3)
            self._rl_row1.addWidget(self.btn_create_crate)
            self._rl_row1.addWidget(self.btn_create_crate_clean)
            self._rl_row1.addWidget(self.btn_save_missing)
            self._rl_sep2.show()
            self._rl_sep3.show()
            self._rl_row2_widget.setVisible(False)
            self._rl_row3_widget.setVisible(False)
        elif font_size <= 14:
            self._rl_row1.addWidget(self._btn_results_fs)
            self._rl_row1.addWidget(self.result_stats)
            self._rl_row1.addStretch()
            self._rl_row1.addWidget(self._select_threshold_group)
            self._rl_row1.addWidget(self.btn_desel)
            self._rl_row1.addWidget(self.btn_inv)
            self._rl_row2.addWidget(self.btn_copy)
            self._rl_row2.addWidget(self.btn_copy_last)
            self._rl_row2.addWidget(self._rl_sep3)
            self._rl_row2.addWidget(self.btn_create_crate)
            self._rl_row2.addWidget(self.btn_create_crate_clean)
            self._rl_row2.addWidget(self.btn_save_missing)
            self._rl_row2.addStretch()
            self._rl_sep2.hide()
            self._rl_sep3.show()
            self._rl_row2_widget.setVisible(True)
            self._rl_row3_widget.setVisible(False)
        else:
            self._rl_row1.addWidget(self._btn_results_fs)
            self._rl_row1.addWidget(self.result_stats)
            self._rl_row1.addStretch()
            self._rl_row2.addWidget(self._select_threshold_group)
            self._rl_row2.addWidget(self.btn_desel)
            self._rl_row2.addWidget(self.btn_inv)
            self._rl_row2.addStretch()
            self._rl_row3.addWidget(self.btn_copy)
            self._rl_row3.addWidget(self.btn_copy_last)
            self._rl_row3.addWidget(self._rl_sep3)
            self._rl_row3.addWidget(self.btn_create_crate)
            self._rl_row3.addWidget(self.btn_create_crate_clean)
            self._rl_row3.addWidget(self.btn_save_missing)
            self._rl_row3.addStretch()
            self._rl_sep2.hide()
            self._rl_sep3.show()
            self._rl_row2_widget.setVisible(True)
            self._rl_row3_widget.setVisible(True)

    def _apply_column_visibility(self):
        """Show/hide table columns based on config visible_columns."""
        vis = self.config.get("visible_columns", {})
        col_map = [
            (COL_LOCK, "lock"), (COL_SELECT, "select"), (COL_SCORE, "score"),
            (COL_FOUND, "found"), (COL_TITOLO_RICHIESTO, "titolo_richiesto"),
            (COL_FILENAME, "filename"), (COL_ARTISTA_SERATO, "artista_serato"),
            (COL_SONG_SERATO, "song_serato"), (COL_GENRE, "genre"),
            (COL_BPM, "bpm"), (COL_COMMENT, "comment"), (COL_PLAYER, "player"),
            (COL_HOTCUE, "hotcue"),
        ]
        default_hidden = {"hotcue"}
        for col_idx, key in col_map:
            hidden = not vis.get(key, key not in default_hidden)
            self.results_table.setColumnHidden(col_idx, hidden)
        self.results_table._fit_columns_to_viewport()

    # ------------------------------------------------------------------
    # Settings & Guide
    # ------------------------------------------------------------------

    def _open_settings(self):
        dlg = SettingsDialog(self.config, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_cfg = dlg.get_config()
            old_theme = self.config.get("theme", "light")
            old_size = self.config.get("font_size", 11)
            old_lang = self.config.get("language", "auto")
            old_fit = self.config.get("table_fit_columns", False)
            self.config.update(new_cfg)
            if dlg._cfg.get("settings_dialog_size"):
                self.config["settings_dialog_size"] = dlg._cfg["settings_dialog_size"]
            save_config(self.config)
            if new_cfg.get("theme") != old_theme or new_cfg.get("font_size") != old_size:
                self._apply_theme(new_cfg["theme"])
            self._apply_column_visibility()
            self.results_table.refresh_hotcue_column()
            if new_cfg.get("table_fit_columns", False) != old_fit:
                self.results_table.apply_fit_columns(new_cfg.get("table_fit_columns", False))
            if new_cfg.get("language") != old_lang:
                set_language(new_cfg["language"])
                self._retranslate_ui()

    def _open_quick_guide(self):
        QuickGuideDialog(self, theme=self._current_theme).exec()

    def _auto_load_library(self):
        mf = self.music_folder_input.text().strip()
        if mf and os.path.isdir(mf):
            self._logger.info("Auto-caricamento libreria: %s", mf)
            QTimer.singleShot(100, lambda: self._load_or_scan_library(mf))

    # ------------------------------------------------------------------
    # Serato detection
    # ------------------------------------------------------------------

    def _update_serato_label(self):
        fs = self.config.get("font_size", 11)
        p = ui_theme.palette()
        base = f"font-weight: bold; font-size: {fs}px; font-style: italic;"
        if self.serato_subcrates:
            serato_drive = get_drive_letter(self.serato_subcrates)
            music_drive = get_drive_letter(self.music_folder_input.text().strip())
            if serato_drive and music_drive and serato_drive != music_drive:
                self.serato_label.setText(
                    tr("serato_wrong_drive", serato=serato_drive, music=music_drive)
                )
                self.serato_label.setStyleSheet(base + f" color: {p['danger']};")
            else:
                self.serato_label.setText(tr("serato_ok", path=self.serato_subcrates))
                self.serato_label.setStyleSheet(base.replace("italic;", "") + f" color: {p['success']};")
        else:
            self.serato_label.setText(tr("serato_not_detected_full"))
            self.serato_label.setStyleSheet(base + f" color: {p['danger']};")

    def _resolve_paths_by_volume_label(self):
        """Auto-remap saved paths when the external HDD drive letter changed.

        Called early in startup. If the saved music_folder or serato_folder
        no longer exist (because the user plugged the external HDD into a
        different USB port and Windows assigned a different drive letter),
        try to find a drive with the same volume identifier and update
        both the config and the in-memory state.

        The volume identifier is preferred over the bare volume label
        because the serial number is ALWAYS present on a formatted Windows
        partition — even if the user has not set a custom volume label.
        This means the auto-remap now works for disks that have no label.

        Backward compatibility: if an old config has only the
        `*_volume_label` field (no `*_volume_identifier`), we use the
        label as the identifier. New saves always include the identifier.

        Returns True if at least one path was remapped.
        """
        remapped_any = False

        # --- Music folder ---
        saved_music = self.config.get("music_folder", "")
        # Prefer the new *_volume_identifier (serial-based); fall back to
        # the legacy *_volume_label for configs saved before this update.
        saved_music_id = (
            self.config.get("music_folder_volume_identifier") or
            self.config.get("music_folder_volume_label") or
            ""
        )
        if saved_music and not os.path.isdir(saved_music) and saved_music_id:
            new_music = remap_path_to_current_drive(saved_music, saved_music_id)
            if new_music and new_music != saved_music:
                old_letter = get_drive_letter(saved_music)
                new_letter = get_drive_letter(new_music)
                self._logger.info(
                    "Music folder auto-remapped by identifier %r: '%s' -> '%s'",
                    saved_music_id, saved_music, new_music
                )
                # Migrate the library cache file from the old path hash
                # to the new one, so the user doesn't have to re-scan
                # a 6000-track library just because they plugged the HDD
                # into a different USB port.
                try:
                    old_cache = self._get_cache_path(saved_music)
                    new_cache = self._get_cache_path(new_music)
                    if os.path.exists(old_cache) and not os.path.exists(new_cache):
                        import shutil
                        shutil.move(old_cache, new_cache)
                        self._logger.info(
                            "Library cache migrated: %s -> %s",
                            os.path.basename(old_cache),
                            os.path.basename(new_cache),
                        )
                except Exception as e:
                    self._logger.warning("Cache migration failed (non-fatal): %s", e)

                self.config["music_folder"] = new_music
                # Refresh the volume identifier with the new drive's value
                # in case the serial changed (rare, but possible if the
                # user replaced the disk with one that has the same label).
                self.config["music_folder_volume_identifier"] = get_volume_identifier(new_music)
                self.config["music_folder_volume_label"] = get_volume_label(new_music)
                self.music_folder_input.setText(new_music)
                self.statusBar().showMessage(
                    f"Disco esterno rilevato su {new_letter}: (era {old_letter}:)"
                )
                save_config(self.config)
                remapped_any = True

        # --- Serato folder ---
        saved_serato = self.config.get("serato_folder", "")
        saved_serato_id = (
            self.config.get("serato_folder_volume_identifier") or
            self.config.get("serato_folder_volume_label") or
            ""
        )
        if saved_serato and not os.path.isdir(saved_serato) and saved_serato_id:
            new_serato = remap_path_to_current_drive(saved_serato, saved_serato_id)
            if new_serato and new_serato != saved_serato:
                self._logger.info(
                    "Serato folder auto-remapped by identifier %r: '%s' -> '%s'",
                    saved_serato_id, saved_serato, new_serato
                )
                self.config["serato_folder"] = new_serato
                self.config["serato_folder_volume_identifier"] = get_volume_identifier(new_serato)
                self.config["serato_folder_volume_label"] = get_volume_label(new_serato)
                self.serato_subcrates = new_serato
                save_config(self.config)
                remapped_any = True

        # Also handle the case where music_folder was remapped but serato_folder
        # was set to the OLD music drive — in that case, re-derive serato subcrates
        # from the NEW music folder. This handles the common case where the user
        # had both on the same external HDD and never set serato_folder explicitly.
        if saved_music and not saved_serato:
            new_music_now = self.config.get("music_folder", "")
            if new_music_now and new_music_now != saved_music:
                # The music folder was just remapped — re-detect Serato
                detected = find_serato_subcrates(new_music_now)
                if detected:
                    self._logger.info(
                        "Serato folder re-detected on new music drive: %s",
                        detected
                    )
                    self.serato_subcrates = detected
                    self.config["serato_folder"] = detected
                    self.config["serato_folder_volume_identifier"] = get_volume_identifier(detected)
                    self.config["serato_folder_volume_label"] = get_volume_label(detected)
                    save_config(self.config)
                    remapped_any = True

        return remapped_any

    def _check_serato(self):
        # First, try to auto-remap paths if drive letters have changed
        # (external HDD plugged into a different USB port).
        self._resolve_paths_by_volume_label()

        self.serato_subcrates = find_serato_subcrates(
            self.config.get("music_folder", "")
        )
        if not self.serato_subcrates and self.config.get("serato_folder"):
            path = self.config["serato_folder"]
            if os.path.isdir(path):
                self.serato_subcrates = path
        self._update_serato_label()

    def _browse_serato_folder(self):
        # Default the file dialog to the current music folder's drive, so
        # the user lands on the right external HDD when picking the Serato
        # subcrates folder.
        start_dir = self.music_folder_input.text().strip() or ""
        if not start_dir or not os.path.isdir(start_dir):
            start_dir = os.path.expanduser("~")
        folder = QFileDialog.getExistingDirectory(
            self, tr("dlg_select_serato"), start_dir,
            QFileDialog.Option.ShowDirsOnly,
        )
        if folder:
            self.serato_subcrates = folder
            self.config["serato_folder"] = folder
            # Save BOTH the volume identifier (preferred — works even
            # when the disk has no label) and the legacy volume_label
            # (for backward compat with older builds that only read it).
            self.config["serato_folder_volume_identifier"] = get_volume_identifier(folder)
            self.config["serato_folder_volume_label"] = get_volume_label(folder)
            save_config(self.config)
            self._update_serato_label()

    # ------------------------------------------------------------------
    # Library management
    # ------------------------------------------------------------------

    def _browse_music_folder(self):
        # Start the file dialog on the current music folder (or home if empty)
        # so the user can re-pick the same drive after a USB port change.
        start_dir = self.music_folder_input.text().strip() or ""
        if not start_dir or not os.path.isdir(start_dir):
            start_dir = os.path.expanduser("~")
        folder = QFileDialog.getExistingDirectory(
            self, tr("dlg_select_music"), start_dir,
        )
        if folder:
            self.music_folder_input.setText(folder)
            self.config["music_folder"] = folder
            # Save BOTH the volume identifier (preferred — uses the volume
            # serial number which is always present on a formatted partition,
            # so it works even when the user has not set a custom volume label)
            # and the legacy volume_label (for backward compat with configs
            # saved by older builds that only read the label).
            self.config["music_folder_volume_identifier"] = get_volume_identifier(folder)
            self.config["music_folder_volume_label"] = get_volume_label(folder)
            # If the music folder is on a different drive than the saved
            # serato_folder, reset serato_folder so it gets re-detected
            # on the new music drive (otherwise we'd keep showing the
            # "WRONG DRIVE" warning).
            saved_serato = self.config.get("serato_folder", "")
            if saved_serato:
                serato_drive = get_drive_letter(saved_serato)
                music_drive = get_drive_letter(folder)
                if serato_drive and music_drive and serato_drive != music_drive:
                    self._logger.info(
                        "Music folder changed drive (%s -> %s); resetting serato_folder",
                        serato_drive, music_drive
                    )
                    self.config["serato_folder"] = ""
                    self.config["serato_folder_volume_label"] = ""
                    self.config["serato_folder_volume_identifier"] = ""
            save_config(self.config)
            self.statusBar().showMessage(tr("status_folder", folder=folder))
            self._library_cache_loaded = False
            self._update_scan_button_text()
            # Re-detect Serato subcrates on the new music drive
            self._check_serato()

    def _get_cache_path(self, folder: str) -> str:
        # Delegated to the cache module (returns the .json path).
        from serato_automation import cache as _cache
        return _cache.get_cache_path(folder)

    def _save_library_cache(self, tracks: list, folder: str):
        from serato_automation import cache as _cache
        _cache.save_library_cache(folder, tracks)

    def _load_library_cache(self, folder: str) -> Optional[list]:
        from serato_automation import cache as _cache
        return _cache.load_library_cache(folder)

    def _enable_search_tab(self, enabled: bool):
        """Enable / disable the Library Search tab based on whether a library
        is loaded. Finds the tab dynamically by its widget marker so the
        implementation doesn't depend on tab indices (which shift if the tab
        order ever changes)."""
        try:
            for i in range(self.tabs.count()):
                w = self.tabs.widget(i)
                if getattr(w, "_is_search_tab", False):
                    self.tabs.setTabEnabled(i, enabled)
                    break
        except Exception:
            pass

    def _load_or_scan_library(self, folder: str):
        cached = self._load_library_cache(folder)
        if cached is not None:
            self.library_tracks = cached
            # Merge label/comment from Serato's DB V2 even when loading from
            # cache — the cached values come from audio tags, but the user may
            # have edited label/comment inside Serato, so the DB V2 values
            # are what they actually see in Serato.
            self._merge_serato_label_comment(folder)
            self._library_cache_loaded = True
            self._refresh_library_status()
            self.btn_match.setEnabled(True)
            self._update_scan_button_text()
            self._check_serato()
            # Library loaded -> enable the Library Search tab.
            self._enable_search_tab(True)
            self.statusBar().showMessage(tr("status_library_cache", count=len(cached)))
            return
        self._scan_library()

    def _scan_library(self):
        folder = self.music_folder_input.text().strip()
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(self, tr("title_attention"), tr("msg_select_music_folder"))
            return

        fs = self.config.get("font_size", 11)
        self.library_status.setText(tr("library_scanning"))
        self.library_status.setStyleSheet(
            f"color: #4927af; font-weight: bold; font-size: {fs}px;"
        )
        self.btn_match.setEnabled(False)
        self.match_progress.setVisible(True)
        self.match_progress.setValue(0)

        self._scan_worker = LibraryScanWorker(folder, self.config)
        self._scan_worker.progress.connect(self._on_scan_progress)
        self._scan_worker.finished.connect(self._on_scan_finished)
        self._scan_worker.error.connect(self._on_scan_error)
        self._scan_worker.start()
        self.statusBar().showMessage(tr("status_scanning"))
        self._show_busy(tr("busy_scanning"))

    def _on_scan_progress(self, current, total, message):
        if total > 0:
            self.match_progress.setMaximum(total)
            self.match_progress.setValue(current)
        self.statusBar().showMessage(message)

    def _merge_serato_label_comment(self, folder: str):
        """Read label (tlbl) and comment (tcom) from Serato's database V2 and
        merge them into the in-memory library tracks. Values from the Serato DB
        override the audio-file tag values because that's what the user sees in
        Serato (they may have edited them inside Serato).
        """
        if not folder:
            return
        db_files = []
        try:
            db_files = serato_database.find_all_database_files(folder)
        except Exception:
            pass
        if not db_files:
            return
        # Build a {normalized_rel_path: {"label": str, "comment": str}} map.
        db_map = {}
        for db_path in db_files:
            try:
                db_map.update(serato_database.read_database_label_comment(db_path))
            except Exception as e:
                self._logger.debug("Serato DB label/comment read failed (%s): %s", db_path, e)
        if not db_map:
            return
        merged = 0
        for t in self.library_tracks:
            rel = serato_database.normalize_rel_path(t.filepath or "")
            if rel and rel in db_map:
                vals = db_map[rel]
                if vals.get("label"):
                    t.label = vals["label"]
                if vals.get("comment"):
                    t.comment = vals["comment"]
                merged += 1
        if merged:
            self._logger.info("Label/Comment merge da Serato DB V2: %d tracce", merged)

    def _on_scan_finished(self, tracks):
        self._hide_busy()
        self._hotcue_cache = {}  # library changed: invalidate hotcue counts
        folder = self.music_folder_input.text().strip()
        self.library_tracks = tracks
        # Merge label and comment from Serato's database V2 (the values the
        # user sees in Serato, which may differ from the audio file tags if
        # they were edited inside Serato).
        self._merge_serato_label_comment(folder)
        self._library_cache_loaded = False
        self._refresh_library_status()
        self.btn_match.setEnabled(True)
        self.match_progress.setVisible(False)
        self._update_scan_button_text()
        self._check_serato()
        # Library loaded -> enable the Library Search tab.
        self._enable_search_tab(True)
        self._save_library_cache(tracks, folder)
        self._library_cache_loaded = True

        total_size = sum(t.file_size for t in tracks) / (1024 * 1024)
        # Use scan worker's reader for accurate stats (BUG-015 fix)
        scan_reader = getattr(self._scan_worker, '_reader', None) or LibraryReader(self.config)
        stats = scan_reader.get_stats()
        status_msg = tr("status_library_loaded",
                        count=len(tracks), size=total_size,
                        bpm=stats['has_bpm'], keys=stats['has_key'], comment=stats['has_comment'])
        failed = stats.get('failed_files') or []
        if failed:
            # Surface skipped files so the DJ knows the crate may be incomplete.
            status_msg += tr("status_scan_errors_suffix", count=len(failed))
            self._logger.warning("%d file saltati durante la scansione (vedi log)", len(failed))
        self.statusBar().showMessage(status_msg)

        if not getattr(self, "_auto_scan_done", False):
            self._auto_scan_done = True
            QMessageBox.information(
                self, tr("title_library_loaded"),
                tr(
                    "msg_library_loaded",
                    tracks=len(tracks),
                    bpm=stats['has_bpm'],
                    key=stats['has_key'],
                    comment=stats['has_comment'],
                ),
            )

    def _on_scan_error(self, message):
        self._hide_busy()
        fs = self.config.get("font_size", 11)
        self.library_status.setText(tr("library_scan_error"))
        self.library_status.setStyleSheet(
            f"color: #c0392b; font-weight: bold; font-size: {fs}px;"
        )
        self.match_progress.setVisible(False)
        QMessageBox.critical(self, tr("title_error"), message)

    # ------------------------------------------------------------------
    # Playlist management
    # ------------------------------------------------------------------

    def _load_playlist_file(self):
        filepath, _ = QFileDialog.getOpenFileName(
            self, tr("dlg_load_playlist"), os.path.expanduser("~"),
            "Playlist (*.txt *.csv *.m3u *.m3u8);;All (*)",
        )
        if not filepath:
            return
        # utf-8-sig FIRST so a BOM-prefixed file is read correctly (utf-8
        # succeeds on a BOM file but leaves \ufeff glued to the first track
        # line, which the matcher then sees as a stray char in the artist).
        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                with open(filepath, "r", encoding=enc) as f:
                    self.playlist_input.setPlainText(f.read())
                break
            except UnicodeDecodeError:
                continue

    def _clear_playlist(self):
        self.playlist_input.clear()
        self.results_table.setRowCount(0)
        self.match_results = []
        self._update_action_buttons(False)
        self.tabs.setTabEnabled(1, False)

    def _update_playlist_row_count(self):
        """Live-update the row counter under the playlist_input box.

        Counts non-empty lines (stripped) so blank separators from a paste /
        import don't inflate the number. Gives the user immediate feedback
        that an import landed the expected track count (e.g. 125 vs a
        truncated 100).
        """
        if not hasattr(self, "_playlist_row_counter"):
            return
        text = self.playlist_input.toPlainText() if hasattr(self, "playlist_input") else ""
        count = sum(1 for ln in text.splitlines() if ln.strip())
        if count:
            self._playlist_row_counter.setText(tr("playlist_row_count", count=count))
            self._playlist_row_counter.setStyleSheet(
                "color: #1e8449; font-size: 11px; font-weight: bold; padding: 2px 10px;"
            )
        else:
            self._playlist_row_counter.setText(tr("playlist_row_count_empty"))
            self._playlist_row_counter.setStyleSheet(
                "color: #7f8c8d; font-size: 11px; font-weight: bold; padding: 2px 10px;"
            )

    def _import_from_url(self):
        dialog = ImportUrlDialog(self, config=self.config)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.imported_tracks:
            current = self.playlist_input.toPlainText().strip()
            new_lines = "\n".join(dialog.imported_tracks)
            self.playlist_input.setPlainText(
                f"{current}\n{new_lines}" if current else new_lines
            )
            total = len(self.playlist_input.toPlainText().strip().splitlines())
            self.statusBar().showMessage(
                tr("status_imported_from_url",
                   count=len(dialog.imported_tracks), source=dialog._source, total=total)
            )
            # Spotify anonymous-embed rate limit notice: if exactly 100 tracks
            # came back from a Spotify URL (the embed hard cap), warn the user
            # that they need to configure Spotify API credentials in Settings
            # to get the full playlist.
            if dialog._source == "Spotify" and len(dialog.imported_tracks) == 100:
                QMessageBox.warning(
                    self,
                    tr("title_attention"),
                    tr("spotify_limit_notice", count=100, total="125+"),
                )

    def _show_format_guide(self):
        FormatGuideDialog(self, theme=self._current_theme).exec()

    def _show_algorithm_doc(self):
        AlgorithmDialog(self, theme=self._current_theme).exec()

    def _clean_library(self):
        """Open the clean-library search dialog and fill the Editing tab.

        Search logic (OR): a track is listed when it contains the searched word
        (in title / artist / album / filename) OR — when the checkbox is on — it
        carries mojibake markers in any of those tag fields.
        """
        if not self.library_tracks:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_scan_first"))
            return

        dialog = CleanLibraryDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        self._last_search_word = dialog.search_word
        word = dialog.search_word.lower()
        detect = dialog.detect_mojibake
        if not word and not detect:
            QMessageBox.information(
                self, tr("clean_lib_title"), tr("clean_lib_need_criteria")
            )
            return

        def work():
            matches = []
            for t in self.library_tracks:
                fields = (t.title or "", t.artist or "", t.album or "")
                fname = os.path.basename(t.filepath or "")
                has_moji = detect and any(("Ã" in f or "Â" in f) for f in fields)
                has_word = bool(word) and any(
                    word in f.lower() for f in (fields + (fname,))
                )
                if has_moji or has_word:
                    matches.append(t)
            return matches or None

        matches = self._run_busy(tr("busy_clean_lib"), work)
        if not matches:
            QMessageBox.information(
                self, tr("clean_lib_title"), tr("clean_lib_none_found")
            )
            return
        # GUI-side warm + populate (kept off the worker thread — widget access).
        for t in matches:
            self._hotcue_count(t.filepath or "")
        self._populate_editing_table(matches)

        self._editing_mode = "clean"
        self.tabs.setTabEnabled(2, True)
        self.tabs.setCurrentIndex(2)

    def _find_differences(self):
        """List tracks that are in the music folder but NOT in the Serato library."""
        if not self.library_tracks:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_scan_first"))
            return

        folder = self.music_folder_input.text().strip()
        db_path = serato_database.find_database_file(folder)
        if not db_path:
            QMessageBox.warning(
                self, tr("find_diff_title"), tr("find_diff_no_db")
            )
            return

        total = len(self.library_tracks)

        def work():
            serato_set = serato_database.read_database_normalized_set(db_path)
            return [
                t for t in self.library_tracks
                if serato_database.normalize_rel_path(t.filepath or "") not in serato_set
            ]

        try:
            missing = self._run_busy(tr("busy_find_diff"), work)
        except Exception as e:
            QMessageBox.critical(self, tr("title_error"), str(e))
            return

        if not missing:
            QMessageBox.information(
                self, tr("find_diff_title"), tr("find_diff_none", total=total)
            )
            return

        # Show the missing tracks in the RESULTS tab so the user can reuse the
        # existing "Create crate" action to import them into Serato in one go.
        results = []
        for t in missing:
            if t.artist and t.title:
                disp = f"{t.artist} - {t.title}"
            else:
                disp = t.title or os.path.basename(t.filepath or "")
            pt = PlaylistTrack(artist=t.artist or "", title=t.title or "", original_line=disp)
            cand = CandidateMatch(library_track=t, score=100, confidence=MatchConfidence.EXACT)
            results.append(MatchResult(playlist_track=pt, candidates=[cand]))

        self.match_results = results
        self.results_table._original_order = {}
        self.results_table.populate(results)
        self._apply_column_visibility()
        self._refresh_stats()
        self.tabs.setTabEnabled(1, True)
        self.tabs.setCurrentIndex(1)
        self._update_action_buttons(True)
        self.statusBar().showMessage(
            tr("find_diff_status", count=len(missing), total=total)
        )

    def _find_duplicates(self):
        """Show tracks that appear more than once (same title + artist)."""
        if not self.library_tracks:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_scan_first"))
            return

        def work():
            groups = {}
            for t in self.library_tracks:
                # Ignore parenthetical descriptors: "(Original Mix)" etc.
                key = (normalize_string(t.title), normalize_string(t.artist))
                if not key[0] and not key[1]:
                    continue  # no identity -> can't judge duplication
                groups.setdefault(key, []).append(t)

            dups = []
            for _key, items in groups.items():
                if len(items) > 1:
                    dups.extend(items)
            if not dups:
                return None

            dups.sort(key=lambda t: (
                (t.title or "").lower(),
                (t.artist or "").lower(),
                (t.filepath or "").lower(),
            ))
            return dups

        dups = self._run_busy(tr("busy_duplicates"), work)
        if not dups:
            self._editing_mode = ""
            self.editing_status.setText(tr("dup_none"))
            QMessageBox.information(self, tr("btn_duplicates"), tr("dup_none"))
            return
        # GUI-side warm + populate (kept off the worker thread — widget access).
        for t in dups:
            self._hotcue_count(t.filepath or "")
        self._last_search_word = ""
        self._populate_editing_table(dups)

        self._editing_mode = "duplicates"
        self.editing_status.setText(tr("dup_status", count=len(dups)))
        self.tabs.setTabEnabled(2, True)
        self.tabs.setCurrentIndex(2)

    # ------------------------------------------------------------------
    # Advanced Duplicates (fuzzy title clustering + accordion UI)
    # ------------------------------------------------------------------

    def _on_dup_versioned_filter_changed(self, _index: int):
        """Persist the versioned-filter dropdown choice and re-run the scan so
        the accordion reflects the new filter immediately (with a default A→Z
        sort, per the spec)."""
        val = self._cmb_dup_versioned.currentData() or "non_versioned"
        self.config["dup_adv_filter"] = val
        # Keep the old bool key in sync for any code that still reads it.
        self.config["dup_adv_show_versioned"] = (val == "all")
        try:
            save_config(self.config)
        except Exception:
            pass
        # Changing the filter always re-scans (even if not currently in
        # duplicates_adv mode — so the user can switch filter then click the
        # button). If already viewing, refresh now.
        if getattr(self, "_editing_mode", "") == "duplicates_adv":
            self._find_advanced_duplicates()

    def _on_dup_sort_changed(self, _index: int):
        """Sort dropdown changed -> re-sort the accordion groups now."""
        if getattr(self, "_editing_mode", "") != "duplicates_adv":
            return
        ascending = self._cmb_dup_sort.currentData()
        if ascending is None:
            ascending = True
        self._sort_accordion_groups(bool(ascending))

    def _sort_via_menu(self, ascending: bool):
        """Sort via the fullscreen Actions menu -> sort + sync the dropdown so
        its state matches the visible order."""
        self._sort_accordion_groups(ascending)
        if hasattr(self, "_cmb_dup_sort"):
            self._cmb_dup_sort.blockSignals(True)
            self._cmb_dup_sort.setCurrentIndex(0 if ascending else 1)
            self._cmb_dup_sort.blockSignals(False)

    def _open_versioned_guide(self):
        """Open the 'how to version duplicates' instructions modal."""
        from serato_automation.ui_main.dialogs import VersionedGuideDialog
        VersionedGuideDialog(self, theme=self._current_theme).exec()

    def _find_advanced_duplicates(self):
        """Cluster the library by fuzzy title similarity and show one accordion
        group per cluster (all collapsed), with a similarity % per track.

        On every scan the accordion is sorted A→Z by default (per the user's
        spec); the sort dropdown is reset to A→Z too so its state matches the
        visible order.

        IMPORTANT: even when the current filter finds NO groups, we still enter
        duplicates_adv mode + switch to the editing tab (accordion view). This
        keeps the Versioned filter + Sort dropdowns reachable so the user can
        switch filter (e.g. to 'Show only versioned' or 'Show all') WITHOUT
        having to re-click the button. The info message is shown AFTER the tab
        switch (non-blocking for the workflow)."""
        if not self.library_tracks:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_scan_first"))
            return

        versioned_filter = self.config.get("dup_adv_filter", "non_versioned")
        if versioned_filter not in ("non_versioned", "all", "versioned"):
            versioned_filter = "non_versioned"

        def work():
            from serato_automation.duplicate_finder import find_advanced_duplicates
            return find_advanced_duplicates(self.library_tracks, min_similarity=80,
                                            versioned_filter=versioned_filter)

        groups = self._run_busy(tr("dup_adv_busy"), work)

        # Always enter duplicates_adv mode + build the accordion (empty if no
        # groups matched) + switch to the editing tab so the filter/sort
        # dropdowns are reachable even on an empty result.
        self._editing_mode = "duplicates_adv"
        self._build_duplicate_accordion(groups)
        if groups:
            total_tracks = sum(g["count"] for g in groups)
            self.editing_status.setText(
                tr("dup_adv_status", groups=len(groups), tracks=total_tracks))
        else:
            self.editing_status.setText(tr("dup_adv_none"))
        # Accordion view (page 1) — Save All / Replace / Copy don't apply (each
        # group has its own per-row Save / Delete / Player). But Update Serato
        # stays ENABLED: after saving a row's tags in any accordion, the user
        # can sync the changes to Serato's database V2 with it.
        self._editing_stack.setCurrentIndex(1)
        for btn in (self._btn_edit_save_all, self._btn_edit_replace,
                    self._btn_edit_copy):
            btn.setEnabled(False)
        self._btn_update_serato.setEnabled(True)
        self.tabs.setTabEnabled(2, True)
        self.tabs.setCurrentIndex(2)
        # Default alphabetical sort on every scan + reset the sort dropdown to
        # match (block signals so we don't re-trigger _on_dup_sort_changed).
        self._sort_accordion_groups(True)
        if hasattr(self, "_cmb_dup_sort"):
            self._cmb_dup_sort.blockSignals(True)
            self._cmb_dup_sort.setCurrentIndex(0)  # A→Z
            self._cmb_dup_sort.blockSignals(False)
        # Informational notice ONLY (after the tab switch + accordion build) so
        # the user lands in the editing tab with the dropdowns visible and can
        # immediately switch filter if the default found nothing.
        if not groups:
            QMessageBox.information(
                self, tr("btn_duplicates_advanced"), tr("dup_adv_none"))

    def _sort_accordion_groups(self, ascending: bool):
        """Sort the accordion group widgets by their representative title
        (the text on the header button) in ascending or descending order.
        Operates in-place by removing + re-inserting the group widgets in
        the accordion layout (before the trailing stretch)."""
        vlay = self._dup_accordion_vlayout
        # Collect group widgets (skip the trailing stretch item).
        group_widgets = []
        for i in range(vlay.count() - 1):  # last item is the stretch
            item = vlay.itemAt(i)
            w = item.widget() if item else None
            if w is not None:
                group_widgets.append(w)
        if len(group_widgets) < 2:
            return
        # Extract the title from each group's header button (the QPushButton
        # is the first widget in the group's layout). The text starts with
        # an arrow (▶/▼) + title + (count); strip the arrow.
        def title_key(w):
            try:
                hdr = w.layout().itemAt(0).widget()
                txt = hdr.text()
                # Strip the leading arrow (▶ or ▼) + spaces.
                for arrow in ("\u25B6 ", "\u25BC ", "\u25B6", "\u25BC"):
                    if txt.startswith(arrow):
                        txt = txt[len(arrow):].strip()
                        break
                return txt.lower()
            except Exception:
                return ""
        group_widgets.sort(key=title_key, reverse=not ascending)
        # Remove all group widgets from the layout, then re-insert in order.
        for w in group_widgets:
            vlay.removeWidget(w)
        for w in group_widgets:
            vlay.insertWidget(vlay.count() - 1, w)  # before the stretch

    def _clear_duplicate_accordion(self):
        """Remove all group widgets from the accordion container.

        Stops the column-layout timer + clears the tracked tables FIRST so the
        debounced save handler can't fire against widgets that are about to be
        destroyed (which crashed/froze the UI when the user re-clicked Advanced
        Duplicates right after a delete). Also bumps the dup_adv generation so
        any deferred singleShot rebuild from a prior delete cancels itself
        (the accordion it was meant to patch no longer exists).
        """
        # Stop any pending column-layout save and drop references to the group
        # tables that are about to be deleted.
        if hasattr(self, "_editing_cols_timer"):
            try:
                self._editing_cols_timer.stop()
            except Exception:
                pass
        self._editing_cols_source = None
        self._dup_group_tables = []
        # Bump the generation: deferred rebuilds capture the generation at
        # schedule time and abort if it changed (accordion was cleared/rebuilt).
        self._dup_adv_generation = getattr(self, "_dup_adv_generation", 0) + 1
        vlay = self._dup_accordion_vlayout
        while vlay.count() > 1:  # keep the trailing stretch item
            item = vlay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _build_duplicate_accordion(self, groups):
        """Populate the accordion with one collapsible group per cluster.

        Each group header shows '▶ title (count)'; clicking expands/collapses an
        inline editing table (same columns as the flat Editing table + a trailing
        'Vicinanza' column). All groups start collapsed.

        Tables are built LAZILY: only the header is created up-front (so the
        accordion appears instantly even for hundreds of groups); the table for
        a group is populated the first time the user expands it. The table height
        is set to fit ALL its rows so there is no inner scrollbar — the outer
        accordion scroll handles the page.
        """
        self._clear_duplicate_accordion()   # also resets _dup_group_tables + stops the layout timer
        vlay = self._dup_accordion_vlayout
        p = ui_theme.palette()

        for g in groups:
            group_widget = QWidget()
            group_layout = QVBoxLayout(group_widget)
            group_layout.setContentsMargins(0, 0, 0, 0)
            group_layout.setSpacing(0)

            # Header button (toggle).
            title = g["representative_title"] or "(?)"
            count = g["count"]
            header = QPushButton(f"▶  {title}   ({count})")
            header.setCheckable(True)
            header.setStyleSheet(
                "QPushButton { text-align: left; padding: 8px 12px;"
                f" background: {p['panel_alt']}; color: {p['text']};"
                f" border: 1px solid {p['border']}; border-radius: 6px;"
                " font-weight: bold; }"
                f" QPushButton:hover {{ background: {p['panel']}; }}"
            )
            header.setCursor(Qt.CursorShape.PointingHandCursor)
            header.setToolTip(tr("dup_adv_accordion_tt"))

            # Content container — table is built on first expand (lazy).
            content = QWidget()
            content_layout = QVBoxLayout(content)
            content_layout.setContentsMargins(0, 0, 0, 0)
            content_layout.setSpacing(0)
            content.setVisible(False)
            # Stash the group data on the content widget for the lazy builder.
            content._dup_group = g
            content._dup_table_built = False
            content._dup_header = header   # so a row delete can refresh the count

            def _toggle(checked, hdr=header, cnt=content, ttl=title, c=count):
                try:
                    if checked and not cnt._dup_table_built:
                        self._build_one_dup_group_table(cnt)
                        cnt._dup_table_built = True
                    cnt.setVisible(checked)
                    arrow = "▼" if checked else "▶"
                    hdr.setText(f"{arrow}  {ttl}   ({c})")
                except Exception as e:
                    # Never let a single group's expand crash the whole UI —
                    # log and leave the group collapsed so the rest stays usable.
                    self._logger.warning("Accordion expand failed: %s", e)
                    try:
                        cnt.setVisible(False)
                        hdr.setChecked(False)
                    except Exception:
                        pass

            header.toggled.connect(_toggle)
            group_layout.addWidget(header)
            group_layout.addWidget(content)

            vlay.insertWidget(vlay.count() - 1, group_widget)  # before the stretch

    def _build_one_dup_group_table(self, content):
        """Lazily build the editing table for one accordion group (on first
        expand). Sizing: the table height fits ALL rows so there is no inner
        scrollbar."""
        g = content._dup_group
        content_layout = content.layout()
        group_table = QTableWidget()
        # Track the group context on the table so a row delete can rebuild just
        # this group (keeping the accordion open) instead of re-clustering all.
        group_table._dup_content = content
        group_table._dup_group_data = g
        ncols = E_NUM_COLS + 1  # +1 for the trailing Vicinanza column
        group_table.setColumnCount(ncols)
        headers = MainWindow._editing_headers() + [tr("edit_col_vicinanza")]
        group_table.setHorizontalHeaderLabels(headers)
        group_table.verticalHeader().setVisible(False)
        group_table.setEditTriggers(
            QTableWidget.EditTrigger.DoubleClicked
            | QTableWidget.EditTrigger.EditKeyPressed
        )
        group_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        group_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectItems)
        gh = group_table.horizontalHeader()
        gh.setStretchLastSection(False)
        gh.setSectionsMovable(True)   # allow drag-reorder of columns
        gh.setSectionsClickable(True)  # allow click-to-sort
        gh.setSortIndicatorShown(True)
        gh.sectionClicked.connect(lambda col, t=group_table: self._sort_editing_table(t, col))
        group_table.setColumnWidth(E_COL_FILE, 200)
        group_table.setColumnWidth(E_COL_TITLE, 230)
        group_table.setColumnWidth(E_COL_ARTIST, 170)
        group_table.setColumnWidth(E_COL_ALBUM, 170)
        group_table.setColumnWidth(E_COL_GENRE, 130)
        group_table.setColumnWidth(E_COL_BPM, 60)
        group_table.setColumnWidth(E_COL_LABEL, 120)
        group_table.setColumnWidth(E_COL_COMMENT, 150)
        group_table.setColumnWidth(E_COL_HOTCUE, 70)
        group_table.setColumnWidth(E_COL_LOCATION, 260)
        group_table.setColumnWidth(E_COL_ACTION, 90)
        group_table.setColumnWidth(E_COL_DELETE, 100)
        group_table.setColumnWidth(E_COL_PLAYER, 141)
        vicinanza_col = E_NUM_COLS
        group_table.setColumnWidth(vicinanza_col, 90)

        # Restore the shared column order + widths (same layout as the flat
        # editing table and every other accordion group table).
        self._restoring_editing_cols = True
        try:
            self._apply_editing_layout(group_table)
        finally:
            self._restoring_editing_cols = False
        # Propagate column moves/resizes from this table to all the others.
        gh.sectionResized.connect(lambda *_, t=group_table: self._schedule_save_editing_columns(t))
        gh.sectionMoved.connect(lambda *_, t=group_table: self._schedule_save_editing_columns(t))
        # Auto-save: when a user edits a cell and presses Enter, save
        # automatically (no Save button needed).
        group_table.itemChanged.connect(self._on_editing_cell_changed)
        # Track this table so layout changes on other tables propagate to it.
        self._dup_group_tables.append(group_table)

        group_tracks = [t for t, _s in g["tracks"]]
        entries = [
            {"track": t, "title": t.title or "", "artist": t.artist or "",
             "album": t.album or "", "genre": t.genre or ""}
            for t, _s in g["tracks"]
        ]
        play_handler = lambda r, T=group_tracks: self._player_play_editing_tracks(r, T)
        self._populate_editing_entries(
            entries, table=group_table, play_handler=play_handler, set_global=False)
        for row, (_t, score) in enumerate(g["tracks"]):
            vitem = QTableWidgetItem(f"{score}%")
            vitem.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            vitem.setForeground(score_to_text_color(score))
            vitem.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            group_table.setItem(row, vicinanza_col, vitem)

        # Vertical scrollbar: OFF when the group has <= 5 rows (all rows fit
        # comfortably, no inner scroll); ON only when duplicates exceed 5 so a
        # big group doesn't take the whole screen. The +18 px on the height
        # reserves space for the horizontal scrollbar (when columns overflow the
        # table width) so it never overlaps/covers the last row.
        n_rows = group_table.rowCount()
        hh_h = group_table.horizontalHeader().height() + 2
        row_h = 34
        pad = 18
        if n_rows <= 5:
            group_table.setMinimumHeight(n_rows * row_h + hh_h + pad)
            group_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        else:
            # cap at 5 visible rows + header, inner scroll for the rest
            group_table.setMinimumHeight(5 * row_h + hh_h + pad)
            group_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        content_layout.addWidget(group_table)

    def _rebuild_dup_group_after_delete_guarded(self, table, track, gen):
        """Generation-guarded entry point for the deferred post-delete rebuild.

        If the accordion generation has changed since *gen* was captured (the
        user switched sections / re-clustered / the accordion was cleared), the
        stale singleShot is a no-op — we must not patch an accordion that no
        longer exists (it would create orphan widgets / corrupt the layout /
        freeze the UI on the next interaction).
        """
        if gen != getattr(self, "_dup_adv_generation", 0):
            return
        self._rebuild_dup_group_after_delete(table, track)

    def _rebuild_dup_group_after_delete(self, table, track):
        """After a row delete in an Advanced-Duplicates accordion group, rebuild
        JUST that group (keeping the accordion open) instead of re-clustering
        everything. The deleted track is dropped from the group's data; if the
        group falls below 2 members the whole group widget is removed.
        """
        if table is None or not hasattr(table, "_dup_content"):
            # Fallback (shouldn't happen): full re-cluster.
            self._find_advanced_duplicates()
            return
        # Stop the column-layout timer so it can't fire against the old table
        # while/after we rebuild it (resize events during rebuild would start it
        # with a source that's about to be destroyed).
        if hasattr(self, "_editing_cols_timer"):
            try:
                self._editing_cols_timer.stop()
            except Exception:
                pass
        self._editing_cols_source = None
        content = table._dup_content
        g = table._dup_group_data
        # Drop the deleted track from this group's data.
        g["tracks"] = [(t, s) for (t, s) in g["tracks"] if t is not track]
        g["count"] = len(g["tracks"])
        # Remove the old table from the tracking list.
        if hasattr(self, "_dup_group_tables"):
            self._dup_group_tables = [t for t in self._dup_group_tables if t is not table]
        if g["count"] < 2:
            # Don't auto-remove the group — the user wants to keep editing the
            # remaining track. Rebuild with whatever is left (even 1 track).
            pass
        # Rebuild the group's table with the remaining tracks (keeps indices +
        # player wiring consistent). Remove the old table widget first.
        layout = content.layout()
        while layout.count():
            it = layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        content._dup_table_built = False
        self._build_one_dup_group_table(content)
        content._dup_table_built = True
        content.setVisible(True)  # keep the group expanded
        hdr = getattr(content, "_dup_header", None)
        if hdr is not None:
            ttl = g["representative_title"] or "(?)"
            hdr.setText(f"▼  {ttl}   ({g['count']})")

    def _populate_editing_table(self, tracks):
        """Fill the Editing table from a fresh list of library tracks."""
        # Flush any pending debounced auto-save BEFORE rebuilding the table —
        # otherwise the row references in the dirty set would point at items
        # that are about to be destroyed.
        self._auto_save_flush_now()
        # Leaving Advanced Duplicates mode: fully reset the accordion state so
        # no stale group widgets / pending deferred rebuilds / column-layout
        # timers leak into the new mode (the root cause of the recurring
        # freeze when switching sections after a delete in dup_adv).
        if getattr(self, "_editing_mode", "") == "duplicates_adv":
            self._clear_duplicate_accordion()
        self._editing_saved_paths = set()
        self._editing_sort = (None, True)
        self.editing_table.horizontalHeader().setSortIndicatorShown(False)
        entries = [
            {"track": t, "title": t.title or "", "artist": t.artist or "",
             "album": t.album or "", "genre": t.genre or ""}
            for t in tracks
        ]
        self._populate_editing_entries(entries)
        self.editing_table.horizontalHeader().setSortIndicatorShown(True)
        # Flat-table view (page 0) — make sure the accordion is hidden and the
        # editing toolbar is enabled.
        if hasattr(self, "_editing_stack"):
            self._editing_stack.setCurrentIndex(0)
            for btn in (self._btn_edit_save_all, self._btn_edit_replace,
                        self._btn_edit_copy, self._btn_update_serato):
                btn.setEnabled(len(entries) > 0)

    # ------------------------------------------------------------------
    # Library Search tab — search the whole library by title / artist and
    # show the matches in a flat editing table with the SAME editing
    # capabilities (auto-save, Hide, Delete, Player, sort, drag-reorder).
    # ------------------------------------------------------------------

    def _player_play_search_row(self, row: int):
        """Play audio for the given SEARCH-table row (uses self._search_row_tracks
        so the player stays in sync with the search results)."""
        self._player_play_editing_tracks(row, getattr(self, "_search_row_tracks", []))

    def _capture_search_entries(self):
        """Read the current cell values (including unsaved edits) from the
        search_table into entry dicts (mirrors _capture_editing_entries but
        uses self._search_row_tracks + self.search_table)."""
        table = self.search_table
        rt = getattr(self, "_search_row_tracks", [])
        entries = []
        for row in range(table.rowCount()):
            def _txt(col, r=row):
                it = table.item(r, col)
                return it.text() if it is not None else ""
            track = rt[row] if row < len(rt) else None
            entries.append({
                "track": track,
                "title": _txt(E_COL_TITLE), "artist": _txt(E_COL_ARTIST),
                "album": _txt(E_COL_ALBUM), "genre": _txt(E_COL_GENRE),
            })
        return entries

    def _run_library_search(self):
        """Search the library for tracks whose title OR artist contains ANY of
        the typed words (case-insensitive substring match). Results are shown in
        the search_table with full editing capabilities (same as Advanced
        Duplicates: auto-save on Enter, Hide, Delete, Player, column sort,
        column drag-reorder, shared column layout)."""
        if not hasattr(self, "search_input") or not hasattr(self, "search_table"):
            return
        query = self.search_input.text().strip()
        if not getattr(self, "library_tracks", None):
            self.search_status.setText(tr("search_no_library"))
            self.search_status.setStyleSheet("color: #c0392b; font-weight: bold;")
            # Clear any previous results so the table doesn't show stale rows
            # from before the library was unloaded.
            self._search_row_tracks = []
            self.search_table._row_tracks_list = []
            self._populate_editing_entries(
                [], table=self.search_table,
                play_handler=self._player_play_search_row, set_global=False)
            return
        if len(query) < 2:
            self.search_status.setText(tr("search_too_short"))
            self.search_status.setStyleSheet("color: #c0392b; font-weight: bold;")
            return

        words = [w.lower() for w in query.split() if len(w) >= 2]
        if not words:
            self.search_status.setText(tr("search_too_short"))
            self.search_status.setStyleSheet("color: #c0392b; font-weight: bold;")
            return

        # A track matches if ALL typed words are found somewhere in its
        # combined title+artist text (case-insensitive substring match, AND
        # logic). Each word can appear in either the title or the artist —
        # what matters is that every word is present somewhere.
        # Examples with query "ciao remix":
        #   "cCiAoO remix"           -> both present -> MATCH
        #   "abrtaciaoe bremixe"     -> "ciao" in title, "remix" in artist -> MATCH
        #   "piriCiaogRemixg3"       -> both in the same field -> MATCH
        #   "remix super (ciaodaji)" -> both present -> MATCH
        #   "test ciao"              -> only "ciao", no "remix" -> NO MATCH
        #   "remix prova"            -> only "remix", no "ciao" -> NO MATCH
        matches = []
        for t in self.library_tracks:
            combined = ((t.title or "") + " " + (t.artist or "")).lower()
            if all(w in combined for w in words):
                matches.append(t)

        # Flush any pending debounced auto-save BEFORE rebuilding the table —
        # otherwise the dirty-set row references would point at items that are
        # about to be destroyed (same guard as _populate_editing_table).
        self._auto_save_flush_now()

        # Stop the player if it's currently playing a row in the search table
        # (the rebuild destroys every cell widget — same guard as
        # _populate_editing_entries' _player_stop_current for the editing tab).
        if getattr(self, "_player_current_source", None) == "editing":
            try:
                pw = getattr(self, "_player_active_widget", None)
                if pw is not None and hasattr(self, "search_table") \
                        and pw.parentWidget() is not None \
                        and self._widget_lives_in_table(pw, self.search_table):
                    self._player_stop_current()
            except Exception:
                pass

        # Keep the search_table's track list in sync with what we're about to
        # populate (used by _on_editing_cell_changed / _hide_editing_row /
        # _sort_editing_table to resolve a row → track).
        self._search_row_tracks = matches
        self.search_table._row_tracks_list = matches
        # Mark the editing mode so a subsequent Delete on a search row knows to
        # refresh the search_table (and not the flat editing_table).
        self._editing_mode = "search"
        # Warm the hotcue cache so the Hotcue column populates instantly.
        for t in matches:
            self._hotcue_count(t.filepath or "")

        entries = [{"track": t, "title": t.title or "", "artist": t.artist or "",
                    "album": t.album or "", "genre": t.genre or ""} for t in matches]
        self._populate_editing_entries(
            entries, table=self.search_table,
            play_handler=self._player_play_search_row, set_global=False)

        if matches:
            self.search_status.setText(tr("search_status", count=len(matches)))
            self.search_status.setStyleSheet("color: #1e8449; font-weight: bold;")
        else:
            self.search_status.setText(tr("search_no_results"))
            self.search_status.setStyleSheet("color: #c0392b; font-weight: bold;")

        # Auto-switch to the search tab so the user sees the results.
        for i in range(self.tabs.count()):
            if self.tabs.tabText(i) == tr("tab_search"):
                self.tabs.setCurrentIndex(i)
                break

    @staticmethod
    def _widget_lives_in_table(widget, table) -> bool:
        """True if *widget* is currently a child of *table* (used by the search
        flow to decide whether to stop the player before rebuilding)."""
        try:
            parent = widget.parentWidget()
            while parent is not None:
                if parent is table:
                    return True
                parent = parent.parentWidget()
            return False
        except Exception:
            return False

    def _populate_editing_entries(self, entries, table=None, play_handler=None,
                                  set_global=True):
        # Suppress auto-save during programmatic population.
        self._suppress_auto_save = True
        """(Re)build the Editing table rows from entry dicts.

        Used by the initial fill and by column sorting (which re-reads the current
        cell values, sorts them, and rebuilds so the button columns stay aligned).
        Pass *table* to populate a table other than self.editing_table (used by
        the Advanced Duplicates accordion groups). *play_handler* is the callable
        used for the per-row PlayerCellWidget.play_requested signal (the accordion
        passes a closure bound to that group's track list). When *set_global* is
        False the method does NOT touch self._row_tracks / toolbar buttons.
        """
        table = table or self.editing_table
        # Repopulate destroys every cell widget — stop the player first so the
        # shared QMediaPlayer is not left pointing at a destroyed widget (which
        # would make _on_player_state_changed find None and silently break).
        if getattr(self, "_player_current_source", None) == "editing":
            self._player_stop_current()
        table.setRowCount(0)
        table.setRowCount(len(entries))
        if set_global:
            self._row_tracks = [e["track"] for e in entries]
        saved = getattr(self, "_editing_saved_paths", set())
        saved_hex = "#1a3325" if self._is_dark_theme() else "#eafaf1"
        # Block itemChanged for the whole populate: every setItem / setText
        # below would otherwise emit itemChanged, and a DEFERRED (queued)
        # emission landing AFTER _suppress_auto_save is cleared at the end of
        # this method would re-enter _on_editing_cell_changed and kick off the
        # save -> setBackground -> itemChanged -> ... infinite loop that
        # crashed the app. Blocking at the source means no itemChanged is
        # emitted at all (not now, not later) for the programmatic populate.
        _pop_was_blocked = table.blockSignals(True)

        for row, entry in enumerate(entries):
            track = entry["track"]
            fname = os.path.basename(track.filepath or "")
            file_item = QTableWidgetItem(fname)
            file_item.setToolTip(track.filepath or "")
            file_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            table.setItem(row, E_COL_FILE, file_item)

            for col, field in ((E_COL_TITLE, "title"), (E_COL_ARTIST, "artist"),
                               (E_COL_ALBUM, "album"), (E_COL_GENRE, "genre")):
                item = QTableWidgetItem(entry.get(field, "") or "")
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsEditable
                )
                table.setItem(row, col, item)

            # BPM — read-only (display the track's BPM tag or '-').
            bpm_val = (getattr(track, "bpm", "") or "").strip()
            bpm_item = QTableWidgetItem(bpm_val if bpm_val else "-")
            bpm_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            bpm_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            table.setItem(row, E_COL_BPM, bpm_item)

            # Label — editable (saved to audio tags + Serato DB V2)
            label_val = (getattr(track, "label", "") or "").strip()
            label_item = QTableWidgetItem(label_val if label_val else "-")
            label_item.setFlags(
                Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsEditable
            )
            table.setItem(row, E_COL_LABEL, label_item)

            # Comment — editable (saved to audio tags + Serato DB V2)
            comment_val = (getattr(track, "comment", "") or "").strip()
            comment_item = QTableWidgetItem(comment_val if comment_val else "-")
            comment_item.setFlags(
                Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsEditable
            )
            table.setItem(row, E_COL_COMMENT, comment_item)

            hc = self._hotcue_count(track.filepath or "")
            hc_item = QTableWidgetItem("?" if hc is None else str(hc))
            hc_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            hc_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            table.setItem(row, E_COL_HOTCUE, hc_item)

            if (track.filepath or "") in saved:
                color = QColor(saved_hex)
                for col in (E_COL_FILE,) + E_EDITABLE_COLS:
                    it = table.item(row, col)
                    if it is not None:
                        it.setBackground(color)

            path = track.filepath or ""
            loc_btn = QPushButton(path)
            loc_btn.setToolTip(path + "\n" + tr("edit_open_location_tt"))
            loc_btn.setStyleSheet("text-align: left; padding: 1px 8px;")
            loc_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            loc_btn.clicked.connect(lambda _=False, p=path: self._open_file_location(p))
            table.setCellWidget(row, E_COL_LOCATION, loc_btn)

            btn = QPushButton(tr("edit_confirm_btn"))
            btn.setObjectName("successBtn")
            btn.clicked.connect(
                lambda _=False, r=row, t=track, tbl=table: self._hide_editing_row(r, t, tbl)
            )
            table.setCellWidget(row, E_COL_ACTION, btn)

            del_btn = QPushButton(tr("edit_delete_btn"))
            del_btn.setStyleSheet(
                "QPushButton { background: #c0392b; color: #fff; border: none;"
                " border-radius: 4px; padding: 3px 8px; }"
                " QPushButton:hover { background: #e74c3c; }"
            )
            del_btn.clicked.connect(
                lambda _=False, t=track, tbl=table, r=row: self._editing_delete_row(t, table=tbl, row=r)
            )
            table.setCellWidget(row, E_COL_DELETE, del_btn)

            # Player column — same PlayerCellWidget as the Results table, wired
            # to the SAME shared QMediaPlayer (so playing a row here stops any
            # row playing in the Results table, and vice versa).
            epath = track.filepath or ""
            if epath and os.path.isfile(epath):
                pw = PlayerCellWidget(row, main_window=self)
                pw.set_has_file(True)
                pw.set_track_name(track.display_name or os.path.basename(epath))
                pw.play_requested.connect(play_handler or self._player_play_editing_row)
                pw.pause_requested.connect(self._player_pause)
                pw.seek_requested.connect(self._player_seek)
                table.setCellWidget(row, E_COL_PLAYER, pw)
            else:
                pitem = QTableWidgetItem("-")
                pitem.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                pitem.setForeground(QColor("#bbb"))
                pitem.setFlags(Qt.ItemFlag.NoItemFlags)
                table.setItem(row, E_COL_PLAYER, pitem)

            table.setRowHeight(row, 34)

        if set_global:
            has_rows = len(entries) > 0
            self._btn_edit_save_all.setEnabled(has_rows)
            self._btn_edit_replace.setEnabled(has_rows)
            self._btn_edit_copy.setEnabled(has_rows)
            self._btn_update_serato.setEnabled(has_rows)
            self.editing_status.setText(tr("edit_status_count", count=len(entries)))
        # Restore signals FIRST (so the table is live again for the user's next
        # edit), THEN clear the suppress flag. Any itemChanged that was blocked
        # during populate is gone (blockSignals suppresses at the source — no
        # deferred emission survives the unblock).
        table.blockSignals(_pop_was_blocked)
        # Re-enable auto-save after population.
        self._suppress_auto_save = False

    def _capture_editing_entries(self):
        """Read the current cell values (including unsaved edits) into entries."""
        table = self.editing_table
        entries = []
        for row in range(table.rowCount()):
            def _txt(col):
                it = table.item(row, col)
                return it.text() if it is not None else ""
            entries.append({
                "track": self._row_tracks[row],
                "title": _txt(E_COL_TITLE), "artist": _txt(E_COL_ARTIST),
                "album": _txt(E_COL_ALBUM), "genre": _txt(E_COL_GENRE),
            })
        return entries

    def _sort_editing(self, col):
        """Sort the flat Editing table by a column."""
        self._sort_editing_table(self.editing_table, col)

    def _sort_editing_table(self, table, col):
        """Sort any editing table (flat or accordion group) alphabetically by a
        column. Clicks on Action/Delete/Player columns are ignored."""
        if col in (E_COL_ACTION, E_COL_DELETE, E_COL_PLAYER) or table.rowCount() == 0:
            return
        # Track sort state per-table (stored on the table widget itself).
        prev_col, prev_asc = getattr(table, "_sort_state", (None, True))
        ascending = (not prev_asc) if prev_col == col else True

        # Capture current cell values (including unsaved edits) + tracks.
        row_tracks = getattr(table, "_row_tracks_list", None)
        if row_tracks is None:
            # Flat editing table uses self._row_tracks; accordion uses closure.
            # For the flat table, self._row_tracks is set by _populate_editing_entries.
            # For accordion tables, we extract tracks from the cells.
            row_tracks = []
            for r in range(table.rowCount()):
                # Find the track: check if the table has _dup_group_data
                if hasattr(table, "_dup_group_data"):
                    g = table._dup_group_data
                    if r < len(g["tracks"]):
                        row_tracks.append(g["tracks"][r][0])
                    else:
                        row_tracks.append(None)
                else:
                    rt = getattr(self, "_row_tracks", [])
                    if r < len(rt):
                        row_tracks.append(rt[r])
                    else:
                        row_tracks.append(None)

        def _txt(row, c):
            it = table.item(row, c)
            return it.text() if it is not None else ""

        def sort_key(row):
            t = row_tracks[row] if row < len(row_tracks) else None
            if col == E_COL_FILE:
                return os.path.basename(getattr(t, "filepath", "") or "").lower()
            if col == E_COL_TITLE:
                return _txt(row, E_COL_TITLE).lower()
            if col == E_COL_ARTIST:
                return _txt(row, E_COL_ARTIST).lower()
            if col == E_COL_ALBUM:
                return _txt(row, E_COL_ALBUM).lower()
            if col == E_COL_GENRE:
                return _txt(row, E_COL_GENRE).lower()
            if col == E_COL_BPM:
                return _txt(row, E_COL_BPM).lower()
            if col == E_COL_LABEL:
                return _txt(row, E_COL_LABEL).lower()
            if col == E_COL_COMMENT:
                return _txt(row, E_COL_COMMENT).lower()
            if col == E_COL_HOTCUE:
                c = self._hotcue_count(getattr(t, "filepath", "") or "")
                return c if isinstance(c, int) else -1
            return getattr(t, "filepath", "").lower()

        rows = list(range(table.rowCount()))
        rows.sort(key=sort_key, reverse=not ascending)
        table._sort_state = (col, ascending)

        # Rebuild the table rows in sorted order.
        # For the flat editing table, use _capture_editing_entries + repopulate.
        # For the search_table, use _capture_search_entries + repopulate (same
        # idea, but on a different table + track list).
        # For accordion tables, reorder rows in-place (swap cell contents).
        if table is self.editing_table:
            entries = self._capture_editing_entries()
            # rows is the sorted list of original row indices; map back to the
            # entries in that order. (The previous code used a constant sort
            # key + a permuted re-index that did NOT sort the table.)
            ordered = [entries[r] for r in rows] if len(entries) == len(rows) else entries
            self._populate_editing_entries(ordered)
        elif table is getattr(self, "search_table", None):
            entries = self._capture_search_entries()
            ordered = [entries[r] for r in rows] if len(entries) == len(rows) else entries
            # Re-sync the search_table's track list to the sorted order so the
            # player / auto-save / Hide still resolve the right row.
            self._search_row_tracks = [e["track"] for e in ordered]
            self.search_table._row_tracks_list = self._search_row_tracks
            self._populate_editing_entries(
                ordered, table=self.search_table,
                play_handler=self._player_play_search_row, set_global=False)
        else:
            # Accordion table: reorder g["tracks"] to match the sorted visual
            # order, then REBUILD the table so every Hide/Delete/Player button
            # gets a FRESH row index. The old in-place cell/widget swap left
            # g["tracks"] and the button lambdas' captured row indices out of
            # sync with the visual order -> auto-save wrote the wrong file,
            # Hide/Delete targeted the wrong track, the player played the wrong
            # audio after a column sort.
            g = getattr(table, "_dup_group_data", None)
            if g and len(rows) == len(g["tracks"]):
                g["tracks"] = [g["tracks"][old] for old in rows]
                g["count"] = len(g["tracks"])
                # Rebuild the group table (track=None -> no filtering, just a
                # fresh rebuild with the reordered track list).
                self._rebuild_dup_group_after_delete(table, None)

        order = Qt.SortOrder.AscendingOrder if ascending else Qt.SortOrder.DescendingOrder
        table.horizontalHeader().setSortIndicator(col, order)

    def _row_values(self, row, table=None):
        table = table or self.editing_table
        def _txt(col):
            it = table.item(row, col)
            return it.text() if it is not None else ""
        return (_txt(E_COL_TITLE), _txt(E_COL_ARTIST),
                _txt(E_COL_ALBUM), _txt(E_COL_GENRE),
                _txt(E_COL_LABEL), _txt(E_COL_COMMENT))

    def _hotcue_count(self, path):
        """Number of Serato hotcues for a file (cached). None if unknown."""
        if not path:
            return None
        if not hasattr(self, "_hotcue_cache"):
            self._hotcue_cache = {}
        if path not in self._hotcue_cache:
            try:
                self._hotcue_cache[path] = LibraryReader.count_hotcues(path)
            except Exception:
                self._hotcue_cache[path] = None
        return self._hotcue_cache[path]

    def _open_file_location(self, path: str):
        """Open the containing folder with the file selected (like Explorer)."""
        if not path or not os.path.exists(path):
            QMessageBox.warning(self, tr("title_attention"), path or "")
            return
        try:
            if sys.platform.startswith("win"):
                import subprocess
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", "-R", path])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", os.path.dirname(path)])
        except Exception:
            try:
                os.startfile(os.path.dirname(path))  # type: ignore[attr-defined]
            except Exception:
                pass

    def _write_editing_row(self, row, track, table=None):
        """Write one row's tags to disk and refresh its visuals.

        Returns ``(ok, msg)``; does NOT touch the cache or show dialogs so it can
        be reused both by the per-row button and the 'Save all' action. Pass
        *table* when the row lives in a table other than self.editing_table
        (e.g. an Advanced Duplicates accordion group).
        """
        new_title, new_artist, new_album, new_genre, new_label, new_comment = self._row_values(row, table)

        # Release the audio player if it currently holds this file (Windows would
        # otherwise lock it and the tag write would fail).
        try:
            if self._player.source() == QUrl.fromLocalFile(track.filepath):
                self._player.stop()
                self._player.setSource(QUrl())
        except Exception:
            pass

        ok, msg = LibraryReader.set_tags(
            track.filepath, title=new_title, artist=new_artist,
            album=new_album, genre=new_genre,
            label=new_label if new_label != "-" else "",
            comment=new_comment if new_comment != "-" else "",
        )
        if not ok:
            return (False, msg)

        track.title = new_title
        track.artist = new_artist
        track.album = new_album
        track.genre = new_genre
        track.label = new_label if new_label != "-" else ""
        track.comment = new_comment if new_comment != "-" else ""
        if not hasattr(self, "_editing_saved_paths"):
            self._editing_saved_paths = set()
        self._editing_saved_paths.add(track.filepath or "")

        table = table or self.editing_table
        color = QColor("#1a3325" if self._is_dark_theme() else "#eafaf1")
        # Block itemChanged on the table while setting the saved-row highlight:
        # setBackground -> item.setData(BackgroundRole) -> the table emits
        # itemChanged, which (via _on_editing_cell_changed) would re-trigger a
        # full save -> setBackground -> itemChanged -> ... infinite loop that
        # crashed the app. Blocking here protects EVERY caller of
        # _write_editing_row (auto-save, Save-All, the old per-row confirm),
        # not just the auto-save path.
        was_blocked = table.blockSignals(True)
        try:
            for col in (E_COL_FILE,) + E_EDITABLE_COLS:
                it = table.item(row, col)
                if it is not None:
                    it.setBackground(color)
        finally:
            table.blockSignals(was_blocked)
        return (True, msg)

    def _save_editing_cache(self):
        folder = self.music_folder_input.text().strip()
        if folder:
            try:
                self._save_library_cache(self.library_tracks, folder)
            except Exception:
                pass

    def _editing_confirm_row(self, row, track, table=None):
        ok, msg = self._write_editing_row(row, track, table)
        if not ok:
            QMessageBox.critical(
                self, tr("title_error"), tr("edit_saved_err", error=msg)
            )
            return
        self._save_editing_cache()
        self._auto_update_serato_for_track(track)
        name = f"{track.artist} - {track.title}".strip(" -")
        self.statusBar().showMessage(tr("edit_saved_ok", name=name))

    def _hide_editing_row(self, row, track, table):
        """Hide a row from the table (the old 'Save' button is now 'Hide').
        Removes the row visually — the track stays in the library, just not in
        this list.

        For accordion group tables the group data is updated and then:
          * if the hidden row was the LAST one (count -> 0) the whole accordion
            group widget is removed (header + content + table), so no empty
            "(0)" group is left behind;
          * otherwise the group table is REBUILT with the remaining tracks so
            every remaining Hide/Delete button keeps a fresh row index. A plain
            removeRow would shift the rows down but leave the buttons carrying
            the old captured index, so the next Hide would target the wrong
            visual row.
        """
        # Stop the player if it's on this row.
        if getattr(self, "_player_active_widget", None):
            try:
                pw = self._player_active_widget
                if pw and pw.row == row:
                    self._player_stop_current()
            except Exception:
                pass
        if table is self.editing_table:
            # Flat editing table: just remove the row + update _row_tracks.
            table.removeRow(row)
            rt = getattr(self, "_row_tracks", [])
            if row < len(rt):
                rt.pop(row)
                self._row_tracks = rt
            if hasattr(self, "_row_tracks") and not self._row_tracks:
                for btn in (self._btn_edit_save_all, self._btn_edit_replace,
                            self._btn_edit_copy, self._btn_update_serato):
                    btn.setEnabled(False)
        elif table is getattr(self, "search_table", None):
            # Library Search table: same idea as the flat editing table —
            # remove the row visually + pop the track from the search list.
            table.removeRow(row)
            rt = getattr(self, "_search_row_tracks", [])
            if row < len(rt):
                rt.pop(row)
                self._search_row_tracks = rt
                # Keep the table-side _row_tracks_list in sync so a column sort
                # sees the right tracks.
                try:
                    table._row_tracks_list = self._search_row_tracks
                except Exception:
                    pass
            if not rt:
                # Last row hidden -> show the empty-result status.
                self.search_status.setText(tr("search_no_results"))
                self.search_status.setStyleSheet("color: #c0392b; font-weight: bold;")
            else:
                self.search_status.setText(tr("search_status", count=len(rt)))
                self.search_status.setStyleSheet("color: #1e8449; font-weight: bold;")
        elif hasattr(table, "_dup_group_data"):
            g = table._dup_group_data
            # Remove the hidden track from the group's data.
            g["tracks"] = [(t, s) for (t, s) in g["tracks"] if t is not track]
            g["count"] = len(g["tracks"])
            if g["count"] == 0:
                # Last row hidden -> remove the whole accordion group widget +
                # clean up the tracking list (otherwise _dup_group_tables keeps
                # a reference to the destroyed table and a later
                # _on_editing_cols_changed / _all_editing_tables probe raises
                # RuntimeError against the dead C++ object).
                self._remove_dup_group_for_table(table)
            else:
                # Rebuild the group table so the remaining rows' Hide/Delete
                # buttons keep fresh row indices. DEFERRED via singleShot(0)
                # + generation guard — the Hide button that emitted the signal
                # lives in the table that is deleteLater()'d DURING the rebuild;
                # a synchronous rebuild lets queued paint/mouse events fire on
                # the dead button -> UI freeze (same crash pattern the Delete
                # path fixed at line 3356).
                gen = getattr(self, "_dup_adv_generation", 0)
                src = table
                QTimer.singleShot(
                    0,
                    lambda: self._rebuild_dup_group_after_delete_guarded(src, track, gen)
                )
        self.statusBar().showMessage(f"Row hidden ({track.title or '?'})")

    def _remove_dup_group_for_table(self, table):
        """Remove an accordion group widget (header + content + table) from the
        accordion and clean up all tracking state.

        Used when hiding the LAST row of a group: the group has no duplicates
        left, so the whole accordion entry is removed. Stops the column-layout
        timer + drops the table from _dup_group_tables BEFORE deleting the
        widget so no deferred slot can fire against the dead C++ object.
        """
        try:
            content = getattr(table, "_dup_content", None)
            gw = content.parentWidget() if content is not None else None
            # Stop the column-layout timer so it can't fire against the table
            # we're about to destroy.
            if hasattr(self, "_editing_cols_timer"):
                try:
                    self._editing_cols_timer.stop()
                except Exception:
                    pass
            self._editing_cols_source = None
            # Drop the table from the tracked list.
            if hasattr(self, "_dup_group_tables"):
                self._dup_group_tables = [t for t in self._dup_group_tables
                                          if t is not table]
            if gw is not None:
                gw.setParent(None)
                gw.deleteLater()
        except Exception as e:
            self._logger.warning("Failed to remove dup group widget: %s", e)

    def _auto_save_in_progress(self, item=None):
        """True while an auto-save (triggered by itemChanged) is running.

        Implemented as a count rather than a plain bool so re-entrant calls
        (itemChanged fired synchronously by setBackground inside the save) can
        be detected even when _suppress_auto_save was already True on entry
        (e.g. during populate): the count is bumped on entry and dropped on
        exit, and any itemChanged that arrives while the count > 0 is ignored.
        """
        return getattr(self, "_auto_save_count", 0) > 0

    # --- Auto-save debounce (safety valve) ---
    # The save itself is guarded by blockSignals (see _write_editing_row +
    # _populate_editing_entries + _auto_save_flush) so itemChanged can't
    # re-trigger it. The debounce is an EXTRA safety valve: even if some edge
    # case bypassed the block, the save can only fire at most once per
    # AUTO_SAVE_DEBOUNCE_MS, so the disk can NEVER flood with 5-6 saves/sec
    # (the crash pattern from the user's logs: 14:31, 16:18, 17:22). It also
    # coalesces rapid edits (typing in a cell) into one save per row.
    AUTO_SAVE_DEBOUNCE_MS = 250

    def _auto_save_timer_obj(self):
        """Lazily create + return the single shared debounce timer."""
        t = getattr(self, "_auto_save_debounce", None)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(self._auto_save_flush)
            self._auto_save_debounce = t
            self._auto_save_dirty = {}  # {id(table): (table, {row: track})}
        return t

    def _on_editing_cell_changed(self, item):
        """Auto-save when a user edits a cell and presses Enter / clicks away.
        Connected to itemChanged on the editing tables.

        DEBOUNCED: the actual save is deferred by AUTO_SAVE_DEBOUNCE_MS so rapid
        edits (and any re-entrant itemChanged from setBackground) coalesce into
        ONE save per row. The flush (_auto_save_flush) blocks itemChanged on the
        table for the whole save duration (see blockSignals guard there), so the
        save cannot re-trigger itself. This is the fix for the infinite
        auto-save loop that crashed the app 3 times (14:31, 16:18, 17:22).
        """
        if getattr(self, "_suppress_auto_save", False):
            return
        if self._auto_save_in_progress(item):
            return
        table = item.tableWidget() if hasattr(item, "tableWidget") else None
        if table is None:
            return
        row = item.row()
        # Find the track for this row.
        track = None
        if table is self.editing_table:
            rt = getattr(self, "_row_tracks", [])
            if row < len(rt):
                track = rt[row]
        elif table is getattr(self, "search_table", None):
            # Library Search table: resolve via self._search_row_tracks.
            rt = getattr(self, "_search_row_tracks", [])
            if row < len(rt):
                track = rt[row]
        elif hasattr(table, "_dup_group_data"):
            g = table._dup_group_data
            if row < len(g["tracks"]):
                track = g["tracks"][row][0]
        if track is None:
            return
        # Only auto-save for editable columns.
        col = item.column()
        if col not in E_EDITABLE_COLS:
            return
        # Mark the row dirty + (re)start the debounce timer. The latest track
        # object wins (the row's track is stable, but be defensive).
        timer = self._auto_save_timer_obj()
        dirty = getattr(self, "_auto_save_dirty", None)
        if dirty is None:
            dirty = {}
            self._auto_save_dirty = dirty
        key = id(table)
        entry = dirty.get(key)
        if entry is None:
            entry = (table, {})
            dirty[key] = entry
        entry[1][row] = track
        timer.start(self.AUTO_SAVE_DEBOUNCE_MS)

    def _auto_save_flush(self):
        """Fire the deferred auto-save for every dirty row.

        Block itemChanged on each table for the whole save ( setBackground in
        _write_editing_row would otherwise re-emit itemChanged and re-enter
        _on_editing_cell_changed -> save -> setBackground -> ... = the infinite
        loop that crashed the app ). Clear the dirty set FIRST so a re-entrant
        itemChanged (if any slipped through) adds to a fresh set instead of
        re-saving the same rows in this flush.
        """
        dirty = getattr(self, "_auto_save_dirty", None)
        if not dirty:
            return
        # Snapshot + clear so re-entrant signals queue into a fresh batch.
        snapshot = list(dirty.values())
        dirty.clear()
        self._auto_save_count = getattr(self, "_auto_save_count", 0) + 1
        self._suppress_auto_save = True
        try:
            cache_saved = False
            for table, rows in snapshot:
                # table may have been destroyed (accordion group removed) --
                # probe before touching it.
                try:
                    _ = table.rowCount()  # raises RuntimeError if C++ gone
                except Exception:
                    continue
                was_blocked = table.blockSignals(True)
                try:
                    for row, track in rows.items():
                        try:
                            ok, _msg = self._write_editing_row(row, track, table)
                            if ok and not cache_saved:
                                self._save_editing_cache()
                                cache_saved = True
                            if ok:
                                self._auto_update_serato_for_track(track)
                        except Exception as e:
                            self._logger.warning("Auto-save row failed: %s", e)
                finally:
                    table.blockSignals(was_blocked)
        except Exception as e:
            self._logger.warning("Auto-save flush failed: %s", e)
        finally:
            self._suppress_auto_save = False
            self._auto_save_count = getattr(self, "_auto_save_count", 1) - 1

    def _auto_save_flush_now(self):
        """Flush any pending debounced auto-save immediately (used on close /
        section switch so unsaved edits aren't lost)."""
        t = getattr(self, "_auto_save_debounce", None)
        if t is not None and t.isActive():
            t.stop()
        self._auto_save_flush()

    def _auto_update_serato_for_track(self, track):
        """Update Serato's database V2 for a single track after a row save.
        Silently skips if Serato is running or no DB found."""
        try:
            if serato_database.is_serato_running():
                return
            folder = self.music_folder_input.text().strip()
            if not folder:
                return
            rel = serato_database.normalize_rel_path(track.filepath or "")
            if not rel:
                return
            updates = {rel: {
                "title": track.title or "",
                "artist": track.artist or "",
                "album": track.album or "",
                "genre": track.genre or "",
                "label": getattr(track, "label", "") or "",
                "comment": getattr(track, "comment", "") or "",
            }}
            serato_database.update_all_databases_metadata(folder, updates)
            self._logger.info("Serato DB auto-aggiornato per: %s", track.filepath)
        except Exception as e:
            self._logger.warning("Auto-update Serato fallito: %s", e)

    def _editing_delete_row(self, track, table=None, row=None):
        """Send the track's file to the Recycle Bin and purge it from Serato.

        Cleans Serato thoroughly: removes the entry from the ``database V2`` AND
        from every ``.crate`` file, so the track never reappears (e.g. in the
        Duplicates view). Serato must be closed. Files that are already in the
        Recycle Bin are treated as deleted and the Serato clean-up still runs.
        """
        path = getattr(track, "filepath", "") or ""
        if not path:
            return

        if QMessageBox.question(
            self, tr("edit_delete_btn"),
            tr("edit_delete_confirm", name=os.path.basename(path)),
        ) != QMessageBox.StandardButton.Yes:
            return

        # We are going to edit Serato's database/crates, which requires Serato to
        # be closed (otherwise it would rewrite them on exit and undo our work).
        folder = self.music_folder_input.text().strip()
        if serato_database.is_serato_running():
            QMessageBox.warning(
                self, tr("edit_delete_btn"), tr("update_serato_running")
            )
            return

        # Release the audio player if it currently holds this file.
        try:
            if self._player.source() == QUrl.fromLocalFile(path):
                self._player.stop()
                self._player.setSource(QUrl())
        except Exception:
            pass

        # The actual delete (Recycle Bin + Serato database/crate purge) is run
        # OFF the GUI thread via _run_busy: rewriting Serato's database V2 is
        # slow on large libraries and blocked the event loop, freezing the UI.
        already_trashed = ("$recycle.bin" in path.lower()
                           or "/.trash" in path.lower().replace("\\", "/"))
        first = not getattr(self, "_delete_backup_done", False)

        def _delete_work():
            # Move to the Recycle Bin (may raise). If the file is already
            # trashed or missing, skip straight to the Serato clean-up.
            if os.path.exists(path) and not already_trashed:
                move_to_recycle_bin(path)
            # Purge from EVERY 'database V2' (home/master + per-drive) AND every
            # .crate file so the track never reappears in Serato's browser.
            try:
                serato_database.remove_from_all_databases(folder, [path], backup=first)
            except Exception as e:
                return ("db_err", str(e))
            try:
                serato_database.remove_from_crates(folder, [path])
            except Exception:
                pass
            return ("ok", None)

        try:
            result = self._run_busy(tr("busy_delete"), _delete_work)
        except Exception as e:
            QMessageBox.critical(
                self, tr("title_error"), tr("edit_delete_err", error=str(e))
            )
            return
        if isinstance(result, tuple) and result and result[0] == "db_err":
            QMessageBox.critical(
                self, tr("title_error"), tr("edit_delete_err", error=result[1])
            )
            return
        self._delete_backup_done = True

        # Drop from the in-memory library + cache so it won't reappear (e.g. in
        # the Duplicates view) without needing a rescan.
        try:
            self.library_tracks = [t for t in self.library_tracks if t is not track]
        except Exception:
            pass
        self._save_editing_cache()

        self.statusBar().showMessage(
            tr("edit_deleted", name=os.path.basename(path))
        )

        # In the Duplicates view, re-run the duplicate scan so the table always
        # reflects the current library (a track may stop being a duplicate once
        # its twin is deleted). Otherwise just drop this row from the table.
        mode = getattr(self, "_editing_mode", "")
        if mode == "duplicates":
            self._find_duplicates()
        elif mode == "duplicates_adv":
            # Local removal: rebuild just the affected group (keeping the
            # accordion open) instead of re-clustering everything — the full
            # re-cluster closed every accordion AND destroyed the delete button
            # mid-signal, freezing the UI. Deferred via singleShot(0) so the
            # button's signal handler completes before its widget is rebuilt.
            # The generation guard cancels the rebuild if the accordion has been
            # cleared/rebuilt since (e.g. the user switched sections and came
            # back) so we never patch a stale accordion.
            src = table if (table is not None and hasattr(table, "_dup_content")) else None
            gen = getattr(self, "_dup_adv_generation", 0)
            QTimer.singleShot(0, lambda: self._rebuild_dup_group_after_delete_guarded(src, track, gen))
        elif mode == "search":
            # Library Search: drop the deleted track from the search results
            # and re-populate the search_table (without re-running the search
            # — the user's query is preserved). The in-memory library has
            # already been pruned of the track above.
            rt = getattr(self, "_search_row_tracks", [])
            rt = [t for t in rt if t is not track]
            self._search_row_tracks = rt
            if hasattr(self, "search_table"):
                self.search_table._row_tracks_list = rt
                entries = [e for e in self._capture_search_entries()
                           if e["track"] is not track]
                self._populate_editing_entries(
                    entries, table=self.search_table,
                    play_handler=self._player_play_search_row, set_global=False)
            if hasattr(self, "search_status"):
                if not rt:
                    self.search_status.setText(tr("search_no_results"))
                    self.search_status.setStyleSheet("color: #c0392b; font-weight: bold;")
                else:
                    self.search_status.setText(tr("search_status", count=len(rt)))
                    self.search_status.setStyleSheet("color: #1e8449; font-weight: bold;")
        else:
            entries = [e for e in self._capture_editing_entries()
                       if e["track"] is not track]
            self._populate_editing_entries(entries)

    def _editing_save_all(self):
        tracks = getattr(self, "_row_tracks", [])
        if not tracks:
            return
        total = len(tracks)
        if QMessageBox.question(
            self, tr("clean_lib_title"), tr("edit_save_all_confirm", total=total)
        ) != QMessageBox.StandardButton.Yes:
            return

        ok_count = 0
        failures = []
        for row in range(self.editing_table.rowCount()):
            track = self._row_tracks[row]
            ok, msg = self._write_editing_row(row, track)
            if ok:
                ok_count += 1
            else:
                failures.append(f"  • {os.path.basename(track.filepath or '')}: {msg}")

        self._save_editing_cache()

        if failures:
            QMessageBox.warning(
                self, tr("clean_lib_title"),
                tr(
                    "edit_save_all_errors",
                    ok=ok_count, total=total,
                    failed=len(failures), details="\n".join(failures[:15]),
                ),
            )
        else:
            QMessageBox.information(
                self, tr("clean_lib_title"),
                tr("edit_save_all_done", ok=ok_count, total=total),
            )

    def _update_serato_database(self):
        """Write the metadata of the *saved* table rows into Serato's DB.

        Requires Serato to be closed. Only the tracks whose edits were actually
        saved to disk (green rows) are synced, using their in-memory tag values so
        the database stays consistent with the files.
        """
        # Gather saved tracks from ALL sources (flat editing table AND
        # accordion group tables): use library_tracks filtered by
        # _editing_saved_paths so saves in any accordion are included.
        tracks = list(getattr(self, "_row_tracks", []))
        saved_paths = getattr(self, "_editing_saved_paths", set())
        if saved_paths:
            lt = getattr(self, "library_tracks", [])
            existing = set(id(t) for t in tracks)
            for t in lt:
                if (t.filepath or "") in saved_paths and id(t) not in existing:
                    tracks.append(t)
        if not tracks:
            return
        saved_tracks = [t for t in tracks if (t.filepath or "") in saved_paths]
        if not saved_tracks:
            QMessageBox.information(
                self, tr("edit_update_serato_btn"), tr("update_serato_no_saved")
            )
            return

        if serato_database.is_serato_running():
            QMessageBox.warning(
                self, tr("edit_update_serato_btn"), tr("update_serato_running")
            )
            return

        folder = self.music_folder_input.text().strip()
        if not serato_database.find_all_database_files(folder):
            QMessageBox.warning(
                self, tr("edit_update_serato_btn"), tr("update_serato_no_db")
            )
            return

        if QMessageBox.question(
            self, tr("edit_update_serato_btn"),
            tr("update_serato_confirm", count=len(saved_tracks)),
        ) != QMessageBox.StandardButton.Yes:
            return

        updates = {}
        for track in saved_tracks:
            rel = serato_database.normalize_rel_path(track.filepath or "")
            if rel:
                updates[rel] = {
                    "title": track.title or "",
                    "artist": track.artist or "",
                    "album": track.album or "",
                    "genre": track.genre or "",
                }

        try:
            updated, backup = self._run_busy(
                tr("busy_update_serato"),
                lambda: serato_database.update_all_databases_metadata(folder, updates),
            )
        except Exception as e:
            QMessageBox.critical(self, tr("title_error"), str(e))
            return

        if updated == 0:
            QMessageBox.information(
                self, tr("edit_update_serato_btn"), tr("update_serato_none")
            )
        else:
            QMessageBox.information(
                self, tr("edit_update_serato_btn"),
                tr("update_serato_done", count=updated, backup=backup),
            )

    def _editing_replace(self):
        tracks = getattr(self, "_row_tracks", [])
        if not tracks:
            return
        dialog = ReplaceDialog(self, find_default=getattr(self, "_last_search_word", ""))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        find = dialog.find_text
        if not find:
            QMessageBox.information(
                self, tr("replace_dialog_title"), tr("replace_need_find")
            )
            return
        replacement = dialog.replace_text

        pattern = re.compile(re.escape(find), re.IGNORECASE)
        changed = 0
        table = self.editing_table
        for row in range(table.rowCount()):
            for col in E_EDITABLE_COLS:
                it = table.item(row, col)
                if it is None:
                    continue
                old = it.text()
                new = pattern.sub(replacement, old)
                if new != old:
                    new = re.sub(r"\s{2,}", " ", new).strip()
                    it.setText(new)
                    changed += 1

        QMessageBox.information(
            self, tr("replace_dialog_title"), tr("replace_done", count=changed)
        )

    def _editing_copy_list(self):
        tracks = getattr(self, "_row_tracks", [])
        if not tracks:
            return
        menu = QMenu(self)
        act_files = menu.addAction(tr("edit_copy_filenames"))
        act_titles = menu.addAction(tr("edit_copy_titles"))
        chosen = menu.exec(self._btn_edit_copy.mapToGlobal(
            self._btn_edit_copy.rect().bottomLeft()
        ))
        if chosen is None:
            return

        if chosen == act_files:
            lines = [os.path.basename(t.filepath or "") for t in tracks]
        else:
            table = self.editing_table
            lines = []
            for row in range(table.rowCount()):
                it = table.item(row, E_COL_TITLE)
                lines.append(it.text() if it is not None else "")

        QApplication.clipboard().setText("\n".join(lines))
        self.statusBar().showMessage(tr("edit_copied", count=len(lines)))

    def _is_dark_theme(self) -> bool:
        return getattr(self, "_current_theme", "light") == "dark"

    # ------------------------------------------------------------------
    # Busy indicator (blocks input during long operations)
    # ------------------------------------------------------------------

    def _show_busy(self, message: str):
        """Grey out the UI and show a modal 'please wait' dialog."""
        existing = getattr(self, "_busy_dialog", None)
        if existing is not None:
            existing.set_message(message)
            QApplication.processEvents()
            return
        central = self.centralWidget()
        if central is not None:
            central.setEnabled(False)
        dlg = BusyDialog(message, self)
        self._busy_dialog = dlg
        dlg.show()
        dlg.raise_()
        # Centre over the main window.
        try:
            geo = self.frameGeometry()
            dlg.move(
                geo.center().x() - dlg.width() // 2,
                geo.center().y() - dlg.height() // 2,
            )
        except Exception:
            pass
        QApplication.processEvents()

    def _hide_busy(self):
        dlg = getattr(self, "_busy_dialog", None)
        if dlg is not None:
            dlg.close()
            dlg.deleteLater()
            self._busy_dialog = None
        central = self.centralWidget()
        if central is not None:
            central.setEnabled(True)

    def _run_busy(self, message: str, work_fn):
        """Run a synchronous callable off the GUI thread while showing the busy dialog.

        The callable runs in a worker QThread; a local QEventLoop pumps events so
        the BusyDialog's progress bar animates and the window stays responsive
        while the (file-IO-heavy) work proceeds. The API stays synchronous: the
        caller's next line receives work_fn's return value, or its exception is
        re-raised. work_fn must NOT touch Qt widgets directly (only data / files).
        """
        from PySide6.QtCore import QEventLoop, QThread, Signal

        dlg = BusyDialog(message, self)
        dlg.show()

        class _Worker(QThread):
            done = Signal(object)
            def __init__(self, fn):
                super().__init__()
                self._fn = fn
            def run(self):
                try:
                    self.done.emit(("ok", self._fn()))
                except Exception as e:
                    self.done.emit(("err", e))

        worker = _Worker(work_fn)
        loop = QEventLoop()
        result = {}
        def _on_done(payload):
            result["payload"] = payload
            loop.quit()
        worker.done.connect(_on_done)
        # Auto-cleanup the QThread C++ object when it finishes — otherwise each
        # _run_busy call (Clean-Library, Find-Diff, Duplicates, Delete, Update-
        # Serato) leaks a parentless QThread until app exit.
        worker.finished.connect(worker.deleteLater)
        worker.start()
        loop.exec()          # pumps events while the worker runs → dialog animates
        worker.wait(5000)
        dlg.close()

        payload = result.get("payload")
        if payload and payload[0] == "err":
            raise payload[1]
        return payload[1] if payload else None

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------

    def _run_matching(self):
        text = self.playlist_input.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_enter_playlist"))
            return
        if not self.library_tracks:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_scan_first"))
            return

        parser = PlaylistParser()
        playlist_tracks = parser.parse(text)
        if not playlist_tracks:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_no_tracks"))
            return

        # Deduplicate playlist tracks: if the same artist+title appears more
        # than once (e.g. "Flo Rida - Low (feat. T-Pain)" listed 3 times in
        # the playlist), keep only the FIRST occurrence. The Results tab must
        # show each requested song once, not N times.
        seen = set()
        deduped = []
        for pt in playlist_tracks:
            key = ((pt.artist or "").strip().lower(), (pt.title or "").strip().lower())
            if key not in seen:
                seen.add(key)
                deduped.append(pt)
        if len(deduped) < len(playlist_tracks):
            self._logger.info("Deduplicazione playlist: %d -> %d tracce uniche",
                              len(playlist_tracks), len(deduped))
        playlist_tracks = deduped

        self.match_progress.setVisible(True)
        self.match_progress.setValue(0)
        self.btn_match.setEnabled(False)
        self._update_action_buttons(False)

        self._match_worker = MatchWorker(
            playlist_tracks, self.library_tracks,
            self.config.get("match_thresholds", {}),
            title_locks=self._title_locks,
            bpm_penalty_enabled=self.config.get("bpm_penalty_enabled", False),
            bpm_reference=self.config.get("bpm_reference", 0),
        )
        self._match_worker.progress.connect(self._on_match_progress)
        self._match_worker.finished.connect(self._on_match_finished)
        self._match_worker.error.connect(self._on_match_error)
        self._match_worker.start()

    def _on_match_progress(self, current, total, message):
        if total > 0:
            self.match_progress.setMaximum(total)
            self.match_progress.setValue(current)
        self.statusBar().showMessage(message)

    def _on_match_finished(self, results):
        self.match_results = results
        matched = sum(1 for r in results if r.is_effectively_matched)
        missing = sum(1 for r in results if not r.is_effectively_matched)

        self.results_table._original_order = {}
        self.results_table.populate(results)
        self._apply_column_visibility()
        self._refresh_stats()
        self.match_progress.setVisible(False)
        self.btn_match.setEnabled(True)

        self.tabs.setTabEnabled(1, True)
        self.tabs.setCurrentIndex(1)
        self._update_action_buttons(True)
        self.statusBar().showMessage(
            tr("status_matching_summary", matched=matched, missing=missing)
        )

    def _on_match_error(self, message):
        self.match_progress.setVisible(False)
        self.btn_match.setEnabled(True)
        QMessageBox.critical(self, tr("title_error"), message)

    # ------------------------------------------------------------------
    # Selection & stats
    # ------------------------------------------------------------------

    def _update_select_all_button_label(self, pct_text: str = ""):
        if not hasattr(self, "btn_sel_all"):
            return
        if not pct_text:
            pct_text = self.score_threshold_combo.currentText()
        pct = pct_text.replace("%", "").strip()
        self.btn_sel_all.setText(tr("btn_select_all_ge", pct=pct))
        set_button_alt(self.btn_sel_all, "btn_select_all_tt", pct=pct)

    def _on_select_all(self):
        threshold = self.score_threshold_combo.currentText().replace("%", "")
        try:
            threshold_val = int(threshold)
        except (ValueError, TypeError):
            threshold_val = 50
        self.results_table.select_all_rows(threshold=threshold_val)
        self._refresh_stats()
        self._update_action_buttons(True)

    def _on_deselect_all(self):
        self.results_table.deselect_all_rows()
        self._refresh_stats()
        self._update_action_buttons(True)

    def _on_invert_selection(self):
        self.results_table.invert_selection()
        self._refresh_stats()
        self._update_action_buttons(True)

    def _on_table_selection_changed(self):
        self._refresh_stats()
        self._update_action_buttons(True)

    def _on_copy(self):
        self.results_table.copy_selection()
        self.statusBar().showMessage("Tabella copiata negli appunti.")

    def _on_copy_last(self):
        self.results_table.copy_last_checked()
        self.statusBar().showMessage("Ultima riga spuntata copiata negli appunti.")

    def _refresh_stats(self):
        if not self.match_results:
            self.result_stats.setText("")
            return
        matched = sum(1 for r in self.match_results if r.is_effectively_matched)
        missing = sum(1 for r in self.match_results if not r.is_effectively_matched)
        for_crate = len(self.results_table.get_selected_for_crate())
        for_missing = len(self.results_table.get_selected_for_missing())
        multi = sum(1 for r in self.match_results if r.num_candidates > 1)
        n_locks = len(self._title_locks)
        lock_info = tr("stats_locks", count=n_locks) if n_locks else ""
        self.result_stats.setText(
            tr(
                "stats_line",
                matched=matched,
                missing=missing,
                selected=for_crate,
                excluded=for_missing - missing,
                multi=multi,
                locks=lock_info,
            )
        )

    def _update_action_buttons(self, has_results: bool):
        has_selected = has_results and bool(self.results_table.get_selected_for_crate())
        self.btn_create_crate.setEnabled(has_selected)
        self.btn_create_crate_clean.setEnabled(has_selected)

        # "Salva Mancanti": enabled whenever there are results, disabled only if ALL checked
        if has_results and self.results_table.rowCount() > 0:
            all_checked = all(
                (item := self.results_table.item(i, COL_SELECT))
                and item.checkState() == Qt.CheckState.Checked
                for i in range(self.results_table.rowCount())
            )
            self.btn_save_missing.setEnabled(not all_checked)
        else:
            self.btn_save_missing.setEnabled(False)

        self.btn_copy.setEnabled(has_results)
        self.btn_copy_last.setEnabled(has_results)
        self.btn_sel_all.setEnabled(has_results)
        self.btn_desel.setEnabled(has_results)
        self.btn_inv.setEnabled(has_results)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _create_crate(self):
        selected = self.results_table.get_selected_for_crate()
        if not selected:
            QMessageBox.information(self, tr("title_info"), tr("msg_no_crate_selection"))
            return

        crate_name = self.crate_name_input.text().strip()
        if not crate_name:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_enter_crate_name"))
            return

        music_folder = self.music_folder_input.text().strip()
        if self.serato_subcrates and os.path.isdir(self.serato_subcrates):
            output_dir = self.serato_subcrates
        else:
            output_dir = self.config.get("output_folder", os.path.expanduser("~"))

        is_valid, msg = validate_crate_drive(music_folder, output_dir)
        if not is_valid:
            reply = QMessageBox.critical(
                self, tr("title_wrong_drive"),
                tr("msg_wrong_drive_prompt", msg=msg),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._browse_serato_folder()
                if self.serato_subcrates and os.path.isdir(self.serato_subcrates):
                    is_valid2, msg2 = validate_crate_drive(music_folder, self.serato_subcrates)
                    if not is_valid2:
                        QMessageBox.critical(self, tr("title_error"), tr("msg_wrong_drive_again", msg=msg2))
                        return
                    output_dir = self.serato_subcrates
                else:
                    return
            else:
                return

        writer = CrateWriter()
        crate_path = writer.create_crate_from_results(selected, crate_name, output_dir)

        if crate_path:
            crate_drive = get_drive_letter(output_dir)
            music_drive = get_drive_letter(music_folder)
            drive_info = ""
            if crate_drive and music_drive:
                if crate_drive == music_drive:
                    drive_info = tr("msg_drive_ok", drive=crate_drive)
                else:
                    drive_info = tr("msg_drive_warn", crate=crate_drive, music=music_drive)
            QMessageBox.information(
                self, tr("title_crate_created"),
                tr("msg_crate_ok", name=crate_name, count=len(selected), path=crate_path, drive_info=drive_info),
            )
        else:
            QMessageBox.critical(
                self, tr("title_error"),
                tr("msg_crate_failed"),
            )

    def _save_missing(self):
        missing = self.results_table.get_selected_for_missing()
        if not missing:
            QMessageBox.information(self, tr("title_info"), tr("msg_no_missing"))
            return

        # Default path: config output_folder if set, else Desktop.
        default_dir = self.config.get("output_folder", "").strip()
        if not default_dir or not os.path.isdir(default_dir):
            default_dir = os.path.join(os.path.expanduser("~"), "Desktop")
            if not os.path.isdir(default_dir):
                default_dir = os.path.expanduser("~")
        default_name = datetime.now().strftime("%d_%m") + ".txt"

        filepath, _ = QFileDialog.getSaveFileName(
            self, tr("dlg_save_missing"),
            os.path.join(default_dir, default_name),
            tr("filter_text"),
        )
        if not filepath:
            return

        try:
            with open(filepath, "w", encoding="utf-8") as f:
                for r in missing:
                    pt = r.playlist_track
                    # Prefer the original raw line (what the user typed/pasted).
                    # Fall back to "artist - title" if original_line is empty
                    # (e.g. parsed from a format that didn't preserve it).
                    line = pt.original_line
                    if not line:
                        line = f"{pt.artist} - {pt.title}" if pt.artist else pt.title
                    if line:
                        f.write(line + "\n")
            QMessageBox.information(self, tr("title_saved"), tr("msg_saved_missing", path=filepath, count=len(missing)))
        except Exception as e:
            QMessageBox.critical(self, tr("title_error"), str(e))

    # ------------------------------------------------------------------
    # Title Locks — persistent match confirmations
    # ------------------------------------------------------------------

    def _get_title_locks_path(self) -> str:
        return os.path.join(get_config_dir(), "title_locks.json")

    def _load_title_locks(self) -> dict:
        """Load saved title→filepath mappings from JSON file."""
        path = self._get_title_locks_path()
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                locks = data.get("locks", {})
                if isinstance(locks, dict):
                    self._logger.info("Title locks caricati: %d", len(locks))
                    return locks
        except Exception as e:
            self._logger.warning("Impossibile caricare title locks: %s", e)
        return {}

    def _on_lock_changed(self):
        """Called when a lock is toggled — save and track session change."""
        self._locks_changed_in_session = True
        self._save_title_locks()

    def _save_title_locks(self):
        """Persist title→filepath mappings to JSON file (atomic write)."""
        path = self._get_title_locks_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"locks": self._title_locks}, f, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
            self._logger.info("Title locks salvati: %d", len(self._title_locks))
        except Exception as e:
            self._logger.warning("Impossibile salvare title locks: %s", e)

    def _create_crate_and_clean(self):
        """Create crate AND remove processed rows from results and playlist."""
        selected = self.results_table.get_selected_for_crate()
        if not selected:
            QMessageBox.information(self, tr("title_info"), tr("msg_no_crate_selection"))
            return

        crate_name = self.crate_name_input.text().strip()
        if not crate_name:
            QMessageBox.warning(self, tr("title_attention"), tr("msg_enter_crate_name"))
            return

        music_folder = self.music_folder_input.text().strip()
        if self.serato_subcrates and os.path.isdir(self.serato_subcrates):
            output_dir = self.serato_subcrates
        else:
            output_dir = self.config.get("output_folder", os.path.expanduser("~"))

        is_valid, msg = validate_crate_drive(music_folder, output_dir)
        if not is_valid:
            reply = QMessageBox.critical(
                self, tr("title_wrong_drive"),
                tr("msg_wrong_drive_prompt", msg=msg),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._browse_serato_folder()
                if self.serato_subcrates and os.path.isdir(self.serato_subcrates):
                    is_valid2, msg2 = validate_crate_drive(music_folder, self.serato_subcrates)
                    if not is_valid2:
                        QMessageBox.critical(self, tr("title_error"), tr("msg_wrong_drive_again", msg=msg2))
                        return
                    output_dir = self.serato_subcrates
                else:
                    return
            else:
                return

        writer = CrateWriter()
        crate_path = writer.create_crate_from_results(selected, crate_name, output_dir)

        if not crate_path:
            QMessageBox.critical(
                self, tr("title_error"),
                tr("msg_crate_failed"),
            )
            return

        # --- Clean: remove selected rows from results AND playlist text ---
        remove_ids = {id(r) for r in selected}
        originals_to_remove = {
            r.playlist_track.original_line.strip()
            for r in selected
            if r.playlist_track.original_line and r.playlist_track.original_line.strip()
        }

        # Remove from match_results
        self.match_results = [r for r in self.match_results if id(r) not in remove_ids]

        # Remove from playlist text
        text = self.playlist_input.toPlainText()
        lines = text.split("\n")
        remaining = [l for l in lines if l.strip() not in originals_to_remove]
        self.playlist_input.setPlainText("\n".join(remaining))

        # Refresh table
        self.results_table._original_order = {}
        self.results_table.populate(self.match_results)
        self._refresh_stats()
        self._update_action_buttons(True)

        n_removed = len(selected)
        QMessageBox.information(
            self, tr("title_crate_clean"),
            tr("msg_crate_clean_ok", name=crate_name, count=n_removed, path=crate_path, removed=n_removed),
        )

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    def _open_log_file(self):
        if not os.path.exists(self._log_path):
            QMessageBox.information(self, tr("title_log"), tr("msg_log_not_found", path=self._log_path))
            return
        # Windows: open with the associated app (os.startfile). On macOS/Linux
        # (unsupported but defensive) fall back to the platform opener / editor.
        try:
            if sys.platform.startswith("win"):
                os.startfile(self._log_path)
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", self._log_path])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", self._log_path])
        except Exception:
            QMessageBox.information(self, tr("title_log"), self._log_path)

    def closeEvent(self, event):
        # Flush any pending debounced auto-save so unsaved edits aren't lost.
        self._auto_save_flush_now()
        # Stop audio player before closing (no leaks)
        self._player_cleanup()
        # Cooperative cancellation of running workers — never hard-terminate
        # (QThread.terminate() can leave half-written Serato files / locks).
        # Request interruption, then give each worker up to 5 s to finish.
        for worker in (self._scan_worker, self._match_worker):
            if worker and worker.isRunning():
                worker.requestInterruption()
                worker.wait(5000)
        mf = self.music_folder_input.text().strip()
        if mf:
            self.config["music_folder"] = mf
        if hasattr(self, "results_table"):
            self.results_table._save_column_layout()
        if hasattr(self, "editing_table"):
            self._save_editing_column_layout()
        save_config(self.config)
        # Ensure title locks are saved before closing
        self._save_title_locks()

        # If locks were changed in this session, offer rescan before closing
        if self._locks_changed_in_session and mf and os.path.isdir(mf):
            if self.config.get("skip_rescan_dialog", False):
                # Use saved default answer — no dialog shown
                if self.config.get("default_rescan_answer", "yes") == "yes":
                    event.ignore()
                    self._rescan_and_close()
                    return
                # else: fall through to event.accept()
            else:
                reply = QMessageBox.question(
                    self,
                    tr("title_rescan"),
                    tr("msg_rescan_close"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if reply == QMessageBox.StandardButton.Yes:
                    event.ignore()
                    self._rescan_and_close()
                    return

        event.accept()

    def _rescan_and_close(self):
        """Rescan the library with a big centered progress dialog, then close."""
        mf = self.music_folder_input.text().strip()
        if not mf or not os.path.isdir(mf):
            self.close()
            return

        # Prevent closeEvent from asking again after rescan
        self._locks_changed_in_session = False
        self.setEnabled(False)

        # Big centered progress dialog
        self._close_progress = QProgressDialog(
            tr("msg_rescan_progress"),
            None, 0, 100, self,
        )
        self._close_progress.setWindowTitle(tr("title_rescan_close"))
        self._close_progress.setWindowModality(Qt.WindowModality.WindowModal)
        self._close_progress.setMinimumDuration(0)
        self._close_progress.setCancelButton(None)
        self._close_progress.setAutoClose(False)
        self._close_progress.setAutoReset(False)
        self._close_progress.setStyleSheet("""
            QProgressDialog {
                background-color: #f0f2f5;
                border: 2px solid #4927af;
                border-radius: 10px;
                padding: 20px;
            }
            QProgressDialog QLabel {
                color: #2c3e50;
                font-size: 13px;
                font-weight: bold;
            }
            QProgressBar {
                border: 1px solid #4927af;
                border-radius: 6px;
                text-align: center;
                height: 25px;
                max-width: 100%;
                color: #2c3e50;
                font-weight: bold;
                font-size: 12px;
                background: #e8e0f5;
            }
            QProgressBar::chunk {
                background-color: #4927af;
                border-radius: 5px;
            }
        """)
        self._close_progress.show()
        self._close_progress.setValue(0)

        self._scan_worker = LibraryScanWorker(mf, self.config)
        self._scan_worker.progress.connect(self._on_rescan_close_progress)
        self._scan_worker.finished.connect(self._on_rescan_for_close_finished)
        self._scan_worker.error.connect(self._on_rescan_for_close_error)
        self._scan_worker.start()

    def _on_rescan_close_progress(self, current, total, message):
        if total > 0:
            self._close_progress.setMaximum(total)
            self._close_progress.setValue(current)

    def _on_rescan_for_close_finished(self, tracks):
        folder = self.music_folder_input.text().strip()
        self.library_tracks = tracks
        # Merge label/comment from Serato DB V2 BEFORE saving the cache, so the
        # on-disk cache has the same values the user sees in Serato (not the raw
        # audio-tag values). _on_scan_finished (line 1906) does this; the rescan
        # path was missing it, leaving the cache inconsistent until next launch.
        self._merge_serato_label_comment(folder)
        self._save_library_cache(tracks, folder)
        self._logger.info("Rescan pre-chiusura completato: %d tracce", len(tracks))
        if hasattr(self, '_close_progress') and self._close_progress:
            self._close_progress.close()
            self._close_progress = None
        self.close()

    def _on_rescan_for_close_error(self, message):
        self._logger.warning("Rescan pre-chiusura fallito: %s", message)
        if hasattr(self, '_close_progress') and self._close_progress:
            self._close_progress.close()
            self._close_progress = None
        self.close()


# ===================================================================
# Application entry point
# ===================================================================

def run_app():
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("Serato Playlist Automation")

    window = MainWindow()
    window.showMaximized()

    for mod_name, dep_key in [("rapidfuzz", "dep_rapidfuzz"), ("mutagen", "dep_mutagen")]:
        try:
            __import__(mod_name)
        except ImportError:
            QMessageBox.warning(
                window, tr("title_dependency"),
                tr("msg_dep_missing", mod=mod_name, display=tr(dep_key)),
            )

    sys.exit(app.exec())

__all__ = ['MainWindow', 'run_app']
