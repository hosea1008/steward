"""Third-person RTSP tests using only local media and simulated interruptions."""
from contextlib import contextmanager
from types import SimpleNamespace
import threading

import pytest
from PIL import Image

from steward.ego.real.console import third_camera
from steward.ego.real.console.recording import Turn


def test_sequence_ignores_unrelated_and_invalid_tags():
    class Tag(bytes):
        type = SimpleNamespace(name='SEI_UNREGISTERED')

    frame = SimpleNamespace(side_data=[Tag(b'unrelated'), Tag(b'steward-frame-id-1'),
                                       Tag(b'steward-frame-idbad')])
    assert third_camera.camera_sequence(frame) is None
    frame.side_data.append(Tag(b'steward-frame-id345'))
    assert third_camera.camera_sequence(frame) == 345


@pytest.fixture
def source(tmp_path):
    av = pytest.importorskip('av')
    path = tmp_path/'input.mp4'
    with av.open(str(path), 'w') as output:
        stream = output.add_stream('libx264', rate=30)
        stream.width, stream.height = 128, 96
        stream.options = {'tune': 'zerolatency', 'x264-params': 'keyint=4:min-keyint=4:scenecut=0'}
        for n in range(8):
            frame = av.VideoFrame.from_image(Image.new('RGB', (128, 96), (32*n, 0, 10)))
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    return path


def test_copy_waits_for_keys_preserves_gap_and_indexes_only_muxed_packets(tmp_path, source):
    import av
    cfg = dict(third_camera={'rtsp_url': 'rtsp://fixture', 'fps': 30})
    turn = Turn(tmp_path, 1, cfg, SimpleNamespace(entries={}), None)
    assert turn.third_reader is None
    video = turn.rtsp
    expected = []
    try:
        for offset in (0, 1000):
            connection = object()
            with av.open(str(source)) as media:
                for i, packet in enumerate(media.demux(video=0)):
                    if not i or not packet.size:
                        continue
                    if i >= 4:
                        expected.append(bytes(packet))
                    video.write(packet, connection, turn.started+(offset+33*i)/1000)
            if not offset:
                video.interrupted('fixture disconnect')
        for start, end in [(150, 240), (250, 350), (1000, 1500)]:
            turn.operations.append(dict(task='fixture', start_ms=start, end_ms=end,
                                        cameras={'third': dict(frames=0, dropped=0)}))
    finally:
        turn.close_videos()
    assert video.meta['frames'] == 8
    assert video.meta['stream_interruptions'] == 1
    assert video.meta['first_ms'] == 132 and video.meta['last_ms'] == 1231
    first, empty, last = [op['cameras']['third'] for op in turn.operations]
    assert first['start_frame'] == 0 and first['frames'] == 4
    assert empty['frames'] == 0 and 'source_file' not in empty
    assert last['start_frame'] == 4 and last['source_file'] == video.path.name
    with av.open(str(video.path)) as clip:
        assert [bytes(p) for p in clip.demux(video=0) if p.size] == expected
    with av.open(str(video.path)) as clip:
        assert [round(f.time*1000) for f in clip.decode(video=0)] == video.times


def test_shared_receiver_reopens_and_only_offers_latest_sample(tmp_path, source, monkeypatch):
    import av
    camera = dict(rtsp_url='rtsp://fixture', fps=30)
    turn = Turn(tmp_path, 1, dict(third_camera=camera), SimpleNamespace(entries={}), None)
    motion = SimpleNamespace(task=object(), wam_recorder=turn)
    stop = threading.Event()
    logs = []
    reader = third_camera.ThirdCamera(camera['rtsp_url'], motion, stop, lambda *msg: logs.append(msg))
    attempts = []
    delivered = threading.Event()

    @contextmanager
    def connect(url):
        attempts.append(url)
        if len(attempts) == 1:
            raise ConnectionError('fixture offline')
        with av.open(str(source)) as media:
            def demux(stream):
                yield from media.demux(stream)
                delivered.set()
                stop.wait(3)
            yield SimpleNamespace(streams=media.streams, demux=demux)

    monkeypatch.setattr(third_camera, 'open_rtsp', connect)
    thread = threading.Thread(target=reader.run)
    try:
        thread.start()
        assert delivered.wait(3)
        jpeg, sequence, received = reader.sample(motion.task)
        assert jpeg.startswith(b'\xff\xd8') and sequence is None and received >= turn.started
        assert reader.sample(motion.task) is None
    finally:
        stop.set()
        thread.join(2)
        turn.close_videos()
    assert not thread.is_alive() and len(attempts) == 2
    assert turn.rtsp.meta['frames'] == 8
    assert [row[0] for row in logs[:2]] == ['WARNING', 'INFO']
