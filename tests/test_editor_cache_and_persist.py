"""Regression tests for audit 2026-11-27 P2-4 (the editor re-rastered the
whole window every frame: about 100 ms at 1080p with the default FX) and
P2-5 (messages saved in the editor were lost at the next launch).

GL runs only on a headless EGL context and those tests skip without one;
everything else uses a ``MagicMock`` context, so no window is opened.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

pytest.importorskip('PIL')
pytest.importorskip('moderngl')

_DROPIN_DIR = Path(__file__).resolve().parents[1]
_PKG_NAME = '_cta01_test_pkg'


def _load(stem: str) -> types.ModuleType:
    """Load a drop-in module inside a synthetic package (relative imports)."""
    if _PKG_NAME not in sys.modules:
        pkg = types.ModuleType(_PKG_NAME)
        pkg.__path__ = [str(_DROPIN_DIR)]
        sys.modules[_PKG_NAME] = pkg
    full_name = f'{_PKG_NAME}.{stem}'
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(full_name, _DROPIN_DIR / f'{stem}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


cta_editor = _load('cta_editor')
cta_controller = _load('cta_controller')
CTAEditor = cta_editor.CTAEditor
CTAController = cta_controller.CTAController


def _audio(bass: float = 0.6, treble: float = 0.7, beat: float = 0.5) -> types.SimpleNamespace:
    return types.SimpleNamespace(bass_n=bass, treble_n=treble, beat=beat)


def _count_draws(ed: Any) -> list[int]:
    calls = [0]
    real = ed._draw

    def counting(w: int, h: int):
        calls[0] += 1
        return real(w, h)

    ed._draw = counting
    return calls


# ── P2-4: the static raster is cached ────────────────────────────────────────

def test_idle_editor_with_default_fx_does_not_rerasterize_every_frame() -> None:
    api = MagicMock()
    ed = CTAEditor(api, [('Push the buttons!', '\U0001f44d')])
    ed.open()
    draws = _count_draws(ed)
    for _ in range(40):  # 40 frames at 60 fps also crosses a cursor blink
        ed.render_overlay(640, 480, 1 / 60, _audio())
    assert draws[0] == 1
    # The animated layer is still uploaded every frame, as a sub-rectangle.
    tex = ed._tex
    region_writes = [c for c in tex.write.call_args_list if 'viewport' in c.kwargs]
    assert len(region_writes) == 40
    ed.close(save=False)


def test_typing_or_resizing_rebuilds_the_cached_raster() -> None:
    api = MagicMock()
    ed = CTAEditor(api, [('Push', '')])
    ed.open()
    draws = _count_draws(ed)
    ed.render_overlay(640, 480, 1 / 60, _audio())
    ed._on_text_input('!')
    ed.render_overlay(640, 480, 1 / 60, _audio())
    assert draws[0] == 2
    ed.render_overlay(800, 600, 1 / 60, _audio())
    assert draws[0] == 3
    ed.apply_fx_settings(fx_enabled=False, drip_enabled=False,
                         sparkle_enabled=False, sparkle_density=1.0)
    ed.render_overlay(800, 600, 1 / 60, _audio())
    assert draws[0] == 4
    ed.close(save=False)


@pytest.fixture
def gl_ctx():
    moderngl = pytest.importorskip('moderngl')
    try:
        ctx = moderngl.create_standalone_context(require=330, backend='egl')
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f'no headless EGL context: {exc}')
    yield ctx
    ctx.release()


def test_cached_frame_matches_a_full_redraw(gl_ctx) -> None:
    """The composited texture shows the same picture as a full raster of the
    same state; only the drip lines now sit above text they used to sit
    under, which touches a handful of pixels."""
    api = MagicMock()
    api.ctx = gl_ctx
    ed = CTAEditor(api, [('Push the buttons!', '\U0001f44d'), ('Do the thangs!', '')])
    ed.open()
    for _ in range(3):
        ed.render_overlay(640, 480, 1 / 60, _audio())
    got = np.frombuffer(ed._tex.read(), dtype=np.uint8).reshape(480, 640, 4)
    want = np.asarray(ed._draw(640, 480))
    differing = np.any(got != want, axis=2).mean()
    assert differing < 0.002
    ed.close(save=False)


# ── P2-5: editor-saved messages persist through the runtime store ───────────

class _Store:
    """Dict-backed stand-in for vj_api's runtime-state accessors."""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    def api(self) -> MagicMock:
        api = MagicMock()
        api.get_runtime_state.side_effect = lambda key, default=None: self.data.get(key, default)
        api.set_runtime_state.side_effect = lambda key, value: self.data.__setitem__(key, value)
        return api


def _save_via_editor(controller: Any, result: list[tuple[str, str]]) -> None:
    controller._editor = types.SimpleNamespace(get_result=lambda: result)
    controller._apply_editor_result()


def test_saved_messages_come_back_in_a_new_controller() -> None:
    store = _Store()
    first = CTAController({'messages': ['From config|!']})
    first.set_vj_api(store.api())
    _save_via_editor(first, [('Edited one', '\U0001f525'), ('Edited two', '')])
    assert store.data['cta.messages'] == {
        'version': 1,
        'messages': [{'text': 'Edited one', 'icon': '\U0001f525'},
                     {'text': 'Edited two', 'icon': ''}],
    }
    second = CTAController({'messages': ['From config|!']})
    second.set_vj_api(store.api())
    assert second._messages == [('Edited one', '\U0001f525'), ('Edited two', '')]


def test_ctrl_s_in_the_editor_persists() -> None:
    import sdl2
    store = _Store()
    first = CTAController({})
    first.set_vj_api(store.api())
    first._open_editor()
    first._editor._on_text_input(' now')
    assert first.handle_key(sdl2.SDLK_s, sdl2.KMOD_CTRL) == 'CTA: messages saved'
    second = CTAController({})
    second.set_vj_api(store.api())
    assert second._messages[0][0] == 'Push the buttons! now'


def test_cancel_saves_nothing_and_empty_save_clears_the_override() -> None:
    store = _Store()
    first = CTAController({'messages': ['From config|!']})
    first.set_vj_api(store.api())
    _save_via_editor(first, None)
    assert 'cta.messages' not in store.data
    _save_via_editor(first, [('Kept', '')])
    _save_via_editor(first, [])
    assert store.data['cta.messages'] is None
    second = CTAController({'messages': ['From config|!']})
    second.set_vj_api(store.api())
    assert second._messages == [('From config', '!')]


@pytest.mark.parametrize('raw', [
    {'version': 99, 'messages': [{'text': 'From the future', 'icon': ''}]},
    {'messages': [{'text': 'No version', 'icon': ''}]},
    {'version': 1, 'messages': 'not a list'},
    ['a bare list'],
    {'version': 1, 'messages': [{'text': '   ', 'icon': 'x'}]},
])
def test_unreadable_or_newer_saved_payload_falls_back_to_config(raw: object) -> None:
    store = _Store()
    store.data['cta.messages'] = raw
    controller = CTAController({'messages': ['From config|!']})
    controller.set_vj_api(store.api())
    assert controller._messages == [('From config', '!')]
    assert store.data['cta.messages'] == raw  # never rewritten on load
