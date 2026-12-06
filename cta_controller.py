"""CTA (Call-to-Action) hype overlay controller drop-in.

Owns the message list, cycling/cooldown state, and key dispatch for the
F9 / F10 / Shift+F10 CTA hotkeys.  Alt+F9 opens the live message editor.
Rendering is handled by the core CTAOverlay via VJApi.trigger_cta_custom().
The editor overlay is rendered via PIL blit (cta_editor.CTAEditor).

Config section: [cta]
  enabled      = true          # master enable/disable
  duration_s   = 4.5           # how long each CTA stays on screen
  cooldown_s   = 0.0           # minimum seconds between triggers
  mode         = "cycle"       # "cycle" or "random"
  seed         = 0             # RNG seed for random mode
  messages     = []            # list of {text, icon} dicts or "text|icon" strings;
                               # omit to use the built-in defaults

  # Message editor (Alt+F9) visuals -- gradient/rounded panels, drip
  # (bass/beat-driven edge sag) and sparkle (treble/beat-driven glint
  # accents) instead of flat single-colour rectangles. editor_fx is the
  # master switch; drip/sparkle only ever run when it's also true.
  editor_fx              = true   # master enable for the editor's visual FX
  editor_drip            = true   # animated organic edge sag on box borders
  editor_sparkle         = true   # glinting accents along the panel border
  editor_sparkle_density = 1.0    # multiplier on sparkle particle count

Messages saved in the editor (Ctrl+S) persist in the shared runtime store
(``vj_api.set_runtime_state``) under ``cta.messages`` and win over
``[cta] messages`` at the next launch; saving an empty list clears them.
Saved format, version 1: ``{"version": 1, "messages": [{"text", "icon"}]}``.
"""
from __future__ import annotations

__version__ = '0.10.1'

import logging
import random
import time
from typing import Any

log = logging.getLogger(__name__)

HELP_ENTRIES = [
    ('CTA', 'F9',        'CTA hype overlay (cycle messages)'),
    ('CTA', 'F10',       'CTA: Last song'),
    ('CTA', 'Shift+F10', 'CTA: One more song'),
    ('CTA', 'Alt+F9',    'Open CTA message editor'),
]

# Runtime-store key and format version for editor-saved messages.  Bump the
# version with any change to the saved shape and add the upgrade step to
# CTAController._migrate_saved_messages() in the same commit.
_SAVED_MESSAGES_KEY = 'cta.messages'
_SAVED_MESSAGES_VERSION = 1

_DEFAULT_MESSAGES: list[tuple[str, str]] = [
    ('Push the buttons!', '\U0001f44d'),
    ('Do the thangs!', '\U0001f514'),
    ('Share the love!', '❤️ \U0001f4e4'),
]


class CTAController:
    """Manage CTA message cycling, the message editor, and hotkey dispatch.

    Instantiated at startup from the [cta] config section.  After construction,
    call set_vj_api() to inject the VJApi reference, then register handle_key()
    as a VJApi key handler.  The controller is registered as subsystem 'cta' so
    its render_overlay() is called every frame, which delegates to the editor
    when the editor is open.

    Thread safety: all methods called from the main GL thread only.
    """


    # -- Config editor (core `c`, Performance tab) ---------------------------
    # The editor overlay's PIL raster runs every frame while drip or
    # sparkles animate; these rows are the cost switches.  Applied to the
    # open editor at once and to every later one; core remembers them.
    CONFIG_EDITOR_CATEGORY = 'Performance'
    CONFIG_EDITOR_KEY = 'cta'
    CONFIG_EDITOR_TITLE = 'CTA editor'

    def config_editor_settings(self) -> list[dict[str, object]]:
        """Editor FX master, drip, sparkles and sparkle density."""
        return [
            {'name': 'editor_fx', 'label': 'Editor FX', 'kind': 'toggle',
             'value': 1.0 if self._editor_fx else 0.0,
             'hint': 'Master switch: off draws flat panels, no per-frame raster'},
            {'name': 'editor_drip', 'label': 'Editor drip', 'kind': 'toggle',
             'value': 1.0 if self._editor_drip else 0.0,
             'hint': 'Bass-driven edge sag; re-rasters the editor every frame'},
            {'name': 'editor_sparkle', 'label': 'Editor sparkles', 'kind': 'toggle',
             'value': 1.0 if self._editor_sparkle else 0.0,
             'hint': 'Glinting border accents; re-rasters the editor every frame'},
            {'name': 'editor_sparkle_density', 'label': 'Sparkle density',
             'value': float(self._editor_sparkle_density), 'min': 0.0, 'max': 2.0,
             'display': f'{self._editor_sparkle_density:.2f}x',
             'hint': 'Multiplier on the sparkle particle count'},
        ]

    def set_config_setting(self, name: str, value: float) -> None:
        """Apply a row live; an open editor picks it up on its next frame."""
        if name == 'editor_fx':
            self._editor_fx = float(value) >= 0.5
        elif name == 'editor_drip':
            self._editor_drip = float(value) >= 0.5
        elif name == 'editor_sparkle':
            self._editor_sparkle = float(value) >= 0.5
        elif name == 'editor_sparkle_density':
            self._editor_sparkle_density = max(0.0, min(2.0, float(value)))
        else:
            return
        editor = self._editor
        if editor is not None:
            editor.apply_fx_settings(
                fx_enabled=self._editor_fx, drip_enabled=self._editor_drip,
                sparkle_enabled=self._editor_sparkle,
                sparkle_density=self._editor_sparkle_density,
            )

    def __init__(self, cfg: dict) -> None:
        self._enabled   = bool(cfg.get('enabled', True))
        self._duration_s = max(0.2, float(cfg.get('duration_s', 4.5) or 4.5))
        self._cooldown_s = max(0.0, float(cfg.get('cooldown_s', 0.0) or 0.0))
        self._mode      = str(cfg.get('mode', 'cycle') or 'cycle').strip().lower()
        if self._mode not in {'cycle', 'random'}:
            self._mode = 'cycle'
        self._rng = random.Random(int(cfg.get('seed', 0) or 0))
        self._messages = self._parse_messages(cfg.get('messages', None))
        self._index = -1
        self._last_t = -1e9
        self._vj_api: Any = None
        self._editor: Any = None   # CTAEditor instance while open

        # Message editor visual FX -- see the [cta] config docstring above.
        self._editor_fx = bool(cfg.get('editor_fx', True))
        self._editor_drip = bool(cfg.get('editor_drip', True))
        self._editor_sparkle = bool(cfg.get('editor_sparkle', True))
        self._editor_sparkle_density = max(
            0.0, float(cfg.get('editor_sparkle_density', 1.0) or 1.0)
        )

    # ── Setup ──────────────────────────────────────────────────────────────────

    def set_vj_api(self, api: Any) -> None:
        """Inject the VJApi instance after construction."""
        self._vj_api = api
        self._load_saved_messages()
        try:
            api.register_midi_actions('CTA', [
                ('cta_hype',      'Trigger hype CTA'),
                ('cta_last_song', 'Trigger last-song CTA'),
                ('cta_one_more',  'Trigger one-more CTA'),
            ])
            api.register_midi_action_handler('cta_hype',      self._midi_cta_hype)
            api.register_midi_action_handler('cta_last_song', self._midi_cta_last_song)
            api.register_midi_action_handler('cta_one_more',  self._midi_cta_one_more)
        except Exception as exc:
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).debug('cta-01: MIDI registration failed: %s', exc)

        # Control Room panel (docs/planning/control-room-panel-registry-plan-
        # 2026-09-04.md, P2): registers real, working actions instead of the
        # old hardcoded CR "DROP-INS" panel buttons, which called
        # vj_api.trigger_streaming_cta()/trigger_streaming_song_cta() --
        # methods that never existed anywhere in the codebase, so every
        # press of CTA/LAST SONG silently failed (caught by Control Room's
        # own outer exception handler). The stateful "press again for one
        # more" toggle Control Room kept on its own side is dropped in
        # favor of two independent buttons -- trigger_song() takes
        # one_more explicitly either way, and a fixed button removes the
        # chance of firing the wrong one by forgetting which state it was in.
        try:
            from unicornviz.operator_panels import (  # noqa: PLC0415
                OperatorPanel,
            )
            api.register_operator_panel(OperatorPanel(
                name='cta',
                title='CTA',
                priority=70,
                size='small',
                content=self._operator_panel_content,
                on_action=self._operator_panel_action,
                tooltips={
                    'hype': 'Show the streaming call-to-action overlay',
                    'last_song': 'Announce the last song',
                    'one_more': 'Announce one more song',
                },
            ))
        except Exception as exc:
            import logging  # noqa: PLC0415
            logging.getLogger(__name__).debug('cta-01: operator panel registration failed: %s', exc)

    def _operator_panel_content(self) -> Any:
        """Build the Control Room panel's live state (see registration above)."""
        from unicornviz.operator_panels import (  # noqa: PLC0415
            PanelButton, PanelContent,
        )
        return PanelContent(
            status='ON' if self._enabled else 'OFF',
            buttons=(
                PanelButton('hype', 'HYPE'),
                PanelButton('last_song', 'LAST SONG'),
                PanelButton('one_more', 'ONE MORE'),
            ),
        )

    def _operator_panel_action(self, action: str, _payload: Any) -> str | None:
        """Handle a Control Room panel button; see registration above."""
        if action == 'hype':
            payload = self.trigger_hype()
        elif action == 'last_song':
            payload = self.trigger_song(one_more=False)
        elif action == 'one_more':
            payload = self.trigger_song(one_more=True)
        else:
            return None
        if payload is None:
            return 'CTA: on cooldown or disabled'
        if self._vj_api is not None:
            self._vj_api.trigger_cta_custom(*payload)
        return f'CTA: {payload[0]}'

    def _midi_cta_hype(self) -> None:
        """MIDI handler: fire the next hype CTA via vj_api."""
        payload = self.trigger_hype()
        if payload and self._vj_api is not None:
            self._vj_api.trigger_cta_custom(*payload)

    def _midi_cta_last_song(self) -> None:
        """MIDI handler: fire last-song CTA via vj_api."""
        payload = self.trigger_song(one_more=False)
        if payload and self._vj_api is not None:
            self._vj_api.trigger_cta_custom(*payload)

    def _midi_cta_one_more(self) -> None:
        """MIDI handler: fire one-more-song CTA via vj_api."""
        payload = self.trigger_song(one_more=True)
        if payload and self._vj_api is not None:
            self._vj_api.trigger_cta_custom(*payload)

    def _parse_messages(self, raw: object) -> list[tuple[str, str]]:
        """Parse message list from config, falling back to built-in defaults."""
        if not isinstance(raw, list):
            return list(_DEFAULT_MESSAGES)
        parsed = self._parse_message_items(raw)
        return parsed if parsed else list(_DEFAULT_MESSAGES)

    @staticmethod
    def _parse_message_items(raw: list) -> list[tuple[str, str]]:
        """Parse "text|icon" strings and {text, icon} dicts; blank text is skipped."""
        parsed: list[tuple[str, str]] = []
        for item in raw:
            text = ''
            icon = ''
            if isinstance(item, str):
                parts = item.split('|', 1)
                text = parts[0].strip()
                icon = parts[1].strip() if len(parts) > 1 else ''
            elif isinstance(item, dict):
                text = str(item.get('text', '') or '').strip()
                icon = str(item.get('icon', '') or '').strip()
            if text:
                parsed.append((text, icon))
        return parsed

    def _load_saved_messages(self) -> None:
        """Replace the config/default list with editor-saved messages, if any."""
        getter = getattr(self._vj_api, 'get_runtime_state', None)
        if not callable(getter):
            return
        try:
            raw = getter(_SAVED_MESSAGES_KEY, None)
        except Exception as exc:
            log.warning('CTA: could not read saved messages: %s', exc)
            return
        messages = self._migrate_saved_messages(raw)
        if messages:
            self._messages = messages
            self._index = -1
            log.info('CTA: %d saved messages restored', len(messages))

    def _migrate_saved_messages(self, raw: object) -> list[tuple[str, str]] | None:
        """Return the message list from a saved payload, upgrading older
        format versions; None when nothing usable is stored.

        Version 1 is the first saved format (cta-01 0.10.1); there is no
        older one to upgrade from yet.  A payload from a newer build is left
        alone and the config/default list is used.
        """
        if raw is None:
            return None
        version = raw.get('version') if isinstance(raw, dict) else None
        if not isinstance(version, int) or isinstance(version, bool):
            log.warning('CTA: saved messages have no format version; ignored')
            return None
        if version > _SAVED_MESSAGES_VERSION:
            log.warning('CTA: saved messages use format %d, newer than this build '
                        '(%d); using the configured messages', version,
                        _SAVED_MESSAGES_VERSION)
            return None
        items = raw.get('messages')
        if version != _SAVED_MESSAGES_VERSION or not isinstance(items, list):
            log.warning('CTA: saved messages (format %d) are unreadable; ignored', version)
            return None
        return self._parse_message_items(items) or None

    def _save_messages(self, messages: list[tuple[str, str]]) -> None:
        """Persist the editor result; an empty list clears the saved override."""
        setter = getattr(self._vj_api, 'set_runtime_state', None)
        if not callable(setter):
            return
        payload = None
        if messages:
            payload = {
                'version': _SAVED_MESSAGES_VERSION,
                'messages': [{'text': t, 'icon': i} for t, i in messages],
            }
        try:
            setter(_SAVED_MESSAGES_KEY, payload)
        except Exception as exc:
            log.warning('CTA: could not save messages: %s', exc)

    # ── Public state ───────────────────────────────────────────────────────────

    @property
    def editor_open(self) -> bool:
        """Return True while the CTA message editor modal is visible."""
        return self._editor is not None and bool(getattr(self._editor, 'is_open', False))

    # ── CTA triggering ─────────────────────────────────────────────────────────

    def trigger_hype(self) -> tuple[str, str, float] | None:
        """Return the next hype CTA payload (text, icon, duration_s), or None if blocked."""
        if not self._enabled or not self._messages:
            return None
        now = time.monotonic()
        if now - self._last_t < self._cooldown_s:
            return None
        if self._mode == 'random':
            idx = self._rng.randrange(len(self._messages))
        else:
            idx = (self._index + 1) % len(self._messages)
        self._index = idx
        self._last_t = now
        text, icon = self._messages[idx]
        return (text, icon, self._duration_s)

    def trigger_song(self, one_more: bool = False) -> tuple[str, str, float] | None:
        """Return a song-end CTA payload (text, icon, duration_s), or None if blocked."""
        if not self._enabled:
            return None
        now = time.monotonic()
        if now - self._last_t < self._cooldown_s:
            return None
        self._last_t = now
        text = 'One more song!' if one_more else 'Last song!'
        return (text, '\U0001f3b5', self._duration_s)

    # ── Editor lifecycle ───────────────────────────────────────────────────────

    def _open_editor(self) -> None:
        if self.editor_open:
            return
        try:
            from .cta_editor import CTAEditor  # noqa: PLC0415
        except Exception as exc:
            log.warning('CTAEditor unavailable: %s', exc)
            return
        self._editor = CTAEditor(
            self._vj_api,
            list(self._messages),
            fx_enabled=self._editor_fx,
            drip_enabled=self._editor_drip,
            sparkle_enabled=self._editor_sparkle,
            sparkle_density=self._editor_sparkle_density,
        )
        self._editor.open()

    def _apply_editor_result(self) -> None:
        if self._editor is None:
            return
        result = self._editor.get_result()
        if result is not None:
            self._messages = result if result else list(_DEFAULT_MESSAGES)
            self._index = -1
            self._save_messages(result)
            log.info('CTA messages updated (%d entries)', len(self._messages))
        self._editor = None

    # ── Key handler ────────────────────────────────────────────────────────────

    def handle_key(self, sym: int, mod: int) -> 'str | None | bool':
        """Dispatch CTA hotkeys.  When editor is open, route all keys to it."""
        import sdl2  # noqa: PLC0415
        ctrl  = bool(mod & sdl2.KMOD_CTRL)
        shift = bool(mod & sdl2.KMOD_SHIFT)
        alt   = bool(mod & sdl2.KMOD_ALT)

        # ── Editor mode: all keys go to the editor ─────────────────────────
        if self.editor_open:
            result = self._editor.handle_key(sym, mod)
            if not self._editor.is_open:
                self._apply_editor_result()
            return result

        # ── Alt+F9: open editor ────────────────────────────────────────────
        if sym == sdl2.SDLK_F9 and alt and not ctrl:
            self._open_editor()
            return None

        # ── F9 (no Ctrl/Alt): hype CTA ────────────────────────────────────
        if sym == sdl2.SDLK_F9 and not ctrl and not alt:
            payload = self.trigger_hype()
            if payload is None:
                return 'CTA: cooldown'
            text, icon, duration = payload
            if self._vj_api is not None:
                self._vj_api.trigger_cta_custom(text, icon, duration)
            return 'CTA triggered'

        # ── F10 (no Ctrl): song CTA ───────────────────────────────────────
        if sym == sdl2.SDLK_F10 and not ctrl:
            payload = self.trigger_song(one_more=shift)
            if payload is None:
                return 'CTA: cooldown'
            text, icon, duration = payload
            if self._vj_api is not None:
                self._vj_api.trigger_cta_custom(text, icon, duration)
            return 'CTA triggered'

        return False

    # ── render_overlay: delegate to editor when open ───────────────────────────

    def render_overlay(self, width: int, height: int, dt: float, *args: Any) -> None:
        """Render editor overlay; no-op when editor is closed."""
        if self._editor is not None:
            self._editor.render_overlay(width, height, dt, *args)
