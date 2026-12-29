"""Platform boundaries: raw samples, clock choice and unchanged Linux dispatch."""
from fractions import Fraction
from types import SimpleNamespace
import sys

import pytest

from collector.platforms import camera, clock
from collector.platforms.windows.ego import DirectShowH264Capture
from collector.core.packet import CaptureError


def test_host_clock_uses_qpc_on_windows_and_existing_clock_on_linux(monkeypatch):
    monkeypatch.setattr(clock.time, 'perf_counter_ns', lambda: 101)
    monkeypatch.setattr(clock.time, 'monotonic_ns', lambda: 202)
    monkeypatch.setattr(sys, 'platform', 'win32')
    assert clock.host_time_ns() == 101
    monkeypatch.setattr(sys, 'platform', 'linux')
    assert clock.host_time_ns() == 202


def test_linux_dispatch_keeps_existing_capture_and_control(monkeypatch):
    from collector.devices.ego_yctc.v4l2 import V4l2H264Capture, YctcControl
    monkeypatch.setattr(sys, 'platform', 'linux')
    assert type(camera.ego_capture('/dev/video0', 3200, 1200, 30, 32)) is V4l2H264Capture
    assert type(camera.ego_control('/dev/video0', 'vendor.py')) is YctcControl


class Sample:
    size = 7
    pts = 123456
    time_base = Fraction(1, 10_000_000)
    is_corrupt = False

    def __bytes__(self):
        return b'\x00\x00\x01\x06sei'


class Graph:
    def __init__(self, codec='h264'):
        self.streams = SimpleNamespace(video=[SimpleNamespace(
            codec_context=SimpleNamespace(name=codec), width=3200, height=1200)])
        self.flags = 0
        self.closed = False

    def demux(self, **kwargs):
        yield Sample()

    def close(self):
        self.closed = True


def test_windows_starts_graph_only_at_start_and_retains_packet_and_timestamp(monkeypatch):
    import av
    calls = []
    graph = Graph()
    def open_graph(*args, **kwargs):
        calls.append((args, kwargs))
        return graph
    monkeypatch.setattr(av, 'open', open_graph)
    capture = DirectShowH264Capture('bound-path', 3200, 1200)
    assert capture.prepare()['sequence_origin'] == 'sdk_packet_counter'
    assert calls == []
    capture.start()
    frame = capture.read(0)
    assert frame.payload == bytes(Sample())
    assert frame.driver_timestamp_ns == 12_345_600
    assert frame.driver_timestamp_clock == 'directshow_reference'
    assert calls[0][1]['options']['use_video_device_timestamps'] == '1'
    capture.close()
    assert graph.closed


def test_windows_rejects_format_substitution_and_closes_graph(monkeypatch):
    import av
    graph = Graph(codec='mjpeg')
    monkeypatch.setattr(av, 'open', lambda *a, **kw: graph)
    capture = DirectShowH264Capture('bound-path', 3200, 1200)
    with pytest.raises(CaptureError, match='native H.264'):
        capture.start()
    assert graph.closed and capture.container is None
