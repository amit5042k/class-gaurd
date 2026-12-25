"""Live View starts cameras quickly and keeps recently seen ones ready."""
import time


def _cams(n):
    return [{"id": i, "name": f"Ch {i}", "rtsp_url": f"rtsp://10.9.9.9:554/{i}"}
            for i in range(1, n + 1)]


class _FakeSM:
    """Records when each camera was started; streams 'run' until stopped."""

    def __init__(self):
        self.started, self.running = {}, set()
        self.t0 = time.monotonic()

    def start_stream(self, cid, url, **kw):
        self.started.setdefault(cid, time.monotonic() - self.t0)
        self.running.add(cid)

    def stop_stream(self, cid):
        self.running.discard(cid)

    def is_streaming(self, cid):
        return cid in self.running

    def latest_frame(self, cid):
        return None

    def set_view(self, cid, view):
        pass


def test_sixteen_windows_all_start_within_a_second(qtbot):
    from app.ui.pages.live_view import LiveView
    sm = _FakeSM()
    lv = LiveView(None, sm)
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(16))
    lv._layout_cb.setCurrentIndex(5)                  # 16 windows
    lv.start_all_streams()
    first8 = [sm.started.get(i) for i in range(1, 9)]
    assert all(t is not None and t < 0.2 for t in first8)          # at once
    qtbot.waitUntil(lambda: len(sm.started) == 16, timeout=3000)
    assert max(sm.started.values()) < 1.5                          # was ~6 s


def test_paging_back_reuses_the_running_streams(qtbot):
    from app.ui.pages.live_view import LiveView
    sm = _FakeSM()
    lv = LiveView(None, sm)
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(8))                          # 4 windows: 2 pages
    lv.start_all_streams()
    qtbot.waitUntil(lambda: sm.running >= {1, 2, 3, 4}, timeout=3000)
    lv._go_page(1)
    qtbot.waitUntil(lambda: sm.running >= {5, 6, 7, 8}, timeout=3000)
    sm.started.clear()
    lv._go_page(-1)                                    # back to page 1
    assert not any(i in sm.started for i in (1, 2, 3, 4))          # no reconnect


def test_closing_a_window_stops_its_stream(qtbot):
    from app.ui.pages.live_view import LiveView
    sm = _FakeSM()
    lv = LiveView(None, sm)
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(4))
    lv.start_all_streams()
    qtbot.waitUntil(lambda: 2 in sm.running, timeout=3000)
    lv.close_window(2)
    assert 2 not in sm.running


def test_auto_switch_connects_the_next_page_early(qtbot, monkeypatch):
    from app.ui.pages import live_view as lv_mod
    monkeypatch.setattr(lv_mod, "PRELOAD_BEFORE_S", 9.7)   # preload 0.3 s after start
    sm = _FakeSM()
    lv = lv_mod.LiveView(None, sm)
    qtbot.addWidget(lv)
    lv.load_cameras(_cams(8))
    lv.start_all_streams()
    lv._tour_cb.setCurrentIndex(0)                     # every 10 s
    lv._btn_tour.setChecked(True)
    qtbot.waitUntil(lambda: sm.running >= {5, 6, 7, 8}, timeout=3000)
    assert lv._grid.visible_ids() == [1, 2, 3, 4]      # still on page 1, page 2 ready
    sm.started.clear()
    lv._tour_step()
    assert lv._grid.visible_ids() == [5, 6, 7, 8] and not sm.started
    lv._btn_tour.setChecked(False)
