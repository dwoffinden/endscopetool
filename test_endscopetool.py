"""Unit tests for the protocol helpers."""

from io import BytesIO

import numpy as np
import pytest
import trio
from PIL import Image, ImageFile

from endscopetool import (
    META_ATTEMPTS,
    META_TIMEOUT,
    EndscopeConnection,
    FrameAssembler,
    StreamSnapshot,
    StreamStats,
    absolute_frame_from_raw,
    decode_jpeg,
    describe_system_info,
    draw_battery,
    draw_debug_hud,
    format_battery,
    keep_awake,
    parse_battery,
    parse_reply,
    render_image,
)


def test_frame_counts_up_normally() -> None:
    assert absolute_frame_from_raw(5, 4) == 5


def test_frame_wraps_forward_past_255() -> None:
    assert absolute_frame_from_raw(1, 255) == 257
    assert absolute_frame_from_raw(3, 1000) == 1027


def test_frame_late_part_from_before_wrap() -> None:
    # A straggler from frame 255 arriving after we've moved on to 256.
    assert absolute_frame_from_raw(255, 256) == 255


def test_parse_reply_strips_device_padding() -> None:
    # The real device sends uninitialised buffer bytes after the newline
    # (often 0xaa, sometimes arbitrary bytes before the 0xaa padding).
    raw = b"type=1003&value=50\n\n" + b"\xaa" * 32
    assert parse_reply(raw) == {"type": "1003", "value": "50"}
    raw_garbage = b"type=1003&value=100\n\x04!@" + b"\xaa" * 28
    assert parse_reply(raw_garbage) == {"type": "1003", "value": "100"}


def test_battery() -> None:
    reply = parse_reply(b"type=2001&data=42\n")
    status = parse_battery(reply)
    assert status == 0.42
    assert format_battery(status) == "42%"


def test_battery_charging() -> None:
    # Firmware sends data=101 (>100) when plugged in and charging.
    reply = parse_reply(b"type=2001&data=101\n")
    status = parse_battery(reply)
    assert status == "charging"
    assert format_battery(status) == "charging"

    canvas = np.zeros((48, 80, 3), dtype=np.uint8)
    draw_battery(canvas, x=4, y=4, width=48, height=24, battery=status, thickness=2)
    # Charging icon draws bright yellow lightning bolt pixels (0, 240, 255) BGR.
    assert np.any(np.all(canvas == (0, 240, 255), axis=2))


def test_battery_garbage() -> None:
    assert parse_battery({"type": "2001", "data": "x"}) is None
    assert parse_battery({"type": "2001", "data": "-1"}) is None
    assert parse_battery({"type": "2001"}) is None
    assert format_battery(None) == "unknown"


def test_describe_system_info() -> None:
    info = parse_reply(b"type=2002&w=640&h=480&fps=20&firmware=123&junk=1\n")
    assert describe_system_info(info) == "firmware=123, w=640, h=480, fps=20"
    assert describe_system_info(None) == "unknown"


class ScriptedTransport:
    """Meta transport that answers each send from a script.

    Each script entry is a list of (delay, reply) pairs to deliver in
    response to the corresponding send; an empty list means "lost".
    """

    def __init__(self, nursery: trio.Nursery) -> None:
        self.nursery = nursery
        self.script: list[list[tuple[float, bytes]]] = []
        self.sent: list[bytes] = []
        self.tx, self.rx = trio.open_memory_channel[bytes](100)

    async def send(self, data: bytes) -> None:
        self.sent.append(data)
        for delay, reply in self.script.pop(0) if self.script else []:
            self.nursery.start_soon(self._deliver, delay, reply)

    async def _deliver(self, delay: float, reply: bytes) -> None:
        await trio.sleep(delay)
        self.tx.send_nowait(reply)

    async def recv(self) -> bytes:
        return await self.rx.receive()

    async def aclose(self) -> None:
        pass


@pytest.fixture
def env(nursery: trio.Nursery):
    meta = ScriptedTransport(nursery)
    conn = EndscopeConnection(meta, meta)
    return conn, meta


async def test_immediate_reply(env, autojump_clock: trio.abc.Clock) -> None:
    conn, meta = env
    meta.script = [[(0.01, b"type=2001&data=80\n")]]
    assert await conn.query_battery() == 0.8
    assert len(meta.sent) == 1


async def test_retries_after_lost_reply(env, autojump_clock: trio.abc.Clock) -> None:
    conn, meta = env
    meta.script = [[], [(0.01, b"type=2001&data=80\n")]]
    assert await conn.query_battery() == 0.8
    assert len(meta.sent) == 2


async def test_gives_up_after_all_attempts(env, autojump_clock: trio.abc.Clock) -> None:
    conn, meta = env
    meta.script = [[]] * META_ATTEMPTS
    assert await conn.query_battery() is None
    assert len(meta.sent) == META_ATTEMPTS
    assert trio.current_time() == pytest.approx(META_ATTEMPTS * META_TIMEOUT)


async def test_discards_reply_of_wrong_type(
    env, autojump_clock: trio.abc.Clock
) -> None:
    # A late brightness reply turns up first; it must not be taken as
    # the battery reply.
    conn, meta = env
    meta.script = [[(0.01, b"type=1003&value=50\n"), (0.02, b"type=2001&data=80\n")]]
    assert await conn.query_battery() == 0.8
    assert len(meta.sent) == 1


async def test_discards_late_reply_to_earlier_brightness(
    env, autojump_clock: trio.abc.Clock
) -> None:
    # The reply to an earlier "set 50" arrives during "set 60": same
    # type, different value, so it must be skipped.
    conn, meta = env
    total = META_ATTEMPTS * META_TIMEOUT
    meta.script = [
        # "set 50" gets one reply, but only after we've given up...
        [(total + 0.05, b"type=1003&value=50\n")],
        *[[]] * (META_ATTEMPTS - 1),
        # ...so it turns up during "set 60", before 60's own reply.
        [(0.1, b"type=1003&value=60\n")],
    ]
    assert await conn.set_brightness(50) is None
    assert await conn.set_brightness(60) == 60


def make_packet(
    raw_frame: int,
    part: int,
    num_parts: int,
    payload: bytes,
    rotation: int = 90,
) -> bytes:
    is_last = part == num_parts - 1
    header = bytearray(8)
    header[0] = raw_frame % 256
    header[1] = 1 if is_last else 0
    header[2] = part
    header[3] = num_parts if is_last else 0
    header[4:6] = rotation.to_bytes(2, "big", signed=True)
    return bytes(header) + payload


def test_assembler_parses_signed_sensor_angle() -> None:
    asm = FrameAssembler()
    out = asm.push(make_packet(0, 0, 1, b"ok", rotation=-45), now=1.0)
    assert out is not None
    assert out.rotation == -45


def test_render_image_uses_mount_angle() -> None:
    # Top half bright red, bottom half blue -> upright when (rotation == mount_angle).
    img = np.zeros((100, 100, 3), dtype=np.uint8)
    img[:40, 40:60] = (0, 0, 255)
    img[60:, 40:60] = (255, 0, 0)

    # For a camera with mount_angle=90 and sensorAngle=90, net rotation is 0 deg.
    rendered_90, _ = render_image(img, fullframe=False, rotation=90, mount_angle=90)
    assert tuple(rendered_90[20, 50]) == (0, 0, 255)
    assert tuple(rendered_90[80, 50]) == (255, 0, 0)

    # Default mount_angle=270 with sensorAngle=270 also yields 0 deg net rotation.
    rendered_270, _ = render_image(img, fullframe=False, rotation=270, mount_angle=270)
    assert np.array_equal(rendered_90, rendered_270)


def test_render_image_mirrors_in_screen_space_after_rotation() -> None:
    img = np.zeros((100, 100, 3), dtype=np.uint8)
    # Asymmetric L-shape: red near top, green on one side.
    img[20:30, 45:55] = (0, 0, 255)
    img[45:55, 20:30] = (0, 255, 0)

    for fullframe in (False, True):
        normal, _ = render_image(
            img, fullframe=fullframe, rotation=300, mount_angle=270, mirror=False
        )
        mirrored, _ = render_image(
            img, fullframe=fullframe, rotation=300, mount_angle=270, mirror=True
        )
        # Mirror flips left<->right on screen while preserving vertical gravity orientation.
        assert np.array_equal(mirrored, normal[:, ::-1])


def test_assembler_reorders_parts_and_wraps_past_255() -> None:
    asm = FrameAssembler()
    # Jump gradually up to frame 255, then wrap to 256 (raw 0).
    for f in (100, 200, 255):
        out = asm.push(make_packet(f, 0, 1, b"ok"), now=float(f))
        assert out is not None and out.frame == f

    # Frame 256 (raw 0) arrives out of order: parts 2, 0, 1.
    assert asm.push(make_packet(0, 2, 3, b"C", rotation=180), now=10.0) is None
    assert asm.push(make_packet(0, 0, 3, b"A", rotation=180), now=10.1) is None
    out = asm.push(make_packet(0, 1, 3, b"B", rotation=180), now=10.2)
    assert out is not None
    assert out.frame == 256
    assert out.data == b"ABC"
    assert out.rotation == 180
    assert out.started_at == 10.0


def test_assembler_drops_incomplete_and_ignores_late_stragglers() -> None:
    asm = FrameAssembler()
    # Frame 0 loses part 2.
    assert asm.push(make_packet(0, 0, 3, b"a0"), now=1.0) is None
    assert asm.push(make_packet(0, 1, 3, b"a1"), now=1.01) is None

    # Frame 1 completes -> frame 0 is dropped.
    assert asm.push(make_packet(1, 0, 2, b"b0"), now=1.05) is None
    out = asm.push(make_packet(1, 1, 2, b"b1"), now=1.06)
    assert out is not None and out.frame == 1 and out.data == b"b0b1"
    assert asm.frames == {}

    # A late straggler for frame 0 must not resurrect frame 0 in asm.frames.
    assert asm.push(make_packet(0, 2, 3, b"a2"), now=1.07) is None
    assert asm.frames == {}


def test_assembler_partial_uses_only_contiguous_prefix() -> None:
    asm = FrameAssembler(min_completeness=0.6)
    # Frame 0 has 5 parts; part 3 is lost while part 4 (frame_end=1) arrives.
    # Only the contiguous prefix 0..2 (3/5 = 60%) is usable; part 4 must be
    # excluded because baseline JPEG without restart markers is garbage past
    # the first gap.
    for p, data in ((0, b"p0"), (1, b"p1"), (2, b"p2"), (4, b"p4")):
        assert asm.push(make_packet(0, p, 5, data), now=1.0) is None

    # First packet of frame 1 flushes frame 0 as a partial frame.
    out = asm.push(make_packet(1, 0, 5, b"next"), now=1.05)
    assert out is not None
    assert out.frame == 0
    assert out.partial is True
    assert out.data == b"p0p1p2"
    assert out.prefix_parts == 3
    assert out.expected_parts == 5
    assert out.expected_known is True


def test_assembler_partial_estimates_expected_when_tail_lost() -> None:
    asm = FrameAssembler(min_completeness=0.75)
    # Frame 0 completes with 8 parts so the assembler learns last_num_parts=8.
    for p in range(7):
        assert asm.push(make_packet(0, p, 8, f"{p}".encode()), now=1.0) is None
    full = asm.push(make_packet(0, 7, 8, b"7"), now=1.01)
    assert full is not None and not full.partial

    # Frame 1 loses parts 6 and 7 (including frame_end=1), leaving 6/~8 = 75%.
    for p in range(6):
        assert asm.push(make_packet(1, p, 8, f"b{p}".encode()), now=1.05) is None
    out = asm.push(make_packet(2, 0, 8, b"c0"), now=1.10)
    assert out is not None
    assert out.frame == 1
    assert out.partial is True
    assert out.prefix_parts == 6
    assert out.expected_parts == 8
    assert out.expected_known is False

    # If frame 2 actually grew to 9 parts and lost part 8 (receiving 0..7 with
    # frame_end=0), expected_parts must be at least max(parts) + 2 = 9, not 8.
    for p in range(1, 8):
        assert asm.push(make_packet(2, p, 9, f"c{p}".encode()), now=1.11) is None
    out2 = asm.push(make_packet(3, 0, 9, b"d0"), now=1.15)
    assert out2 is not None
    assert out2.frame == 2
    assert out2.partial is True
    assert out2.prefix_parts == 8
    assert out2.expected_parts == 9
    assert out2.expected_known is False


def test_decode_jpeg_composites_partial_onto_previous_frame() -> None:
    rng = np.random.default_rng(123)
    prev_bgr = np.full((480, 640, 3), (200, 50, 10), dtype=np.uint8)

    # Encode a distinct noisy RGB image as baseline JPEG.
    new_rgb = rng.integers(0, 255, (480, 640, 3), dtype=np.uint8)
    buf = BytesIO()
    Image.fromarray(new_rgb).save(buf, format="JPEG", quality=75)
    full_jpeg = buf.getvalue()

    full_bgr, full_rows = decode_jpeg(full_jpeg, partial=False)
    assert full_rows == 480

    # Truncate to 80% of the byte stream and composite onto prev_bgr.
    truncated = full_jpeg[: int(len(full_jpeg) * 0.8)]
    comp_bgr, valid_rows = decode_jpeg(truncated, partial=True, prev_image_cv=prev_bgr)
    assert 200 < valid_rows < 480
    # Intact top rows match the full decode pixel-for-pixel; bottom rows retain prev_bgr.
    assert np.array_equal(comp_bgr[:valid_rows], full_bgr[:valid_rows])
    assert np.array_equal(comp_bgr[valid_rows:], prev_bgr[valid_rows:])
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False


def test_decode_jpeg_rejects_header_only_truncation() -> None:
    with pytest.raises(OSError):
        decode_jpeg(b"\xff\xd8\xff\xe0\x00\x10JFIF", partial=True)
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False


async def test_fake_battery_drains_then_charges(
    nursery: trio.Nursery, autojump_clock: trio.abc.Clock
) -> None:
    from fake_endscope import FAKE_DRAIN_SECONDS, start_fake_device

    meta, vid = start_fake_device(nursery)
    conn = EndscopeConnection(meta, vid)

    initial = await conn.query_battery()
    assert initial == 1.0

    await trio.sleep(FAKE_DRAIN_SECONDS * 0.8)
    low = await conn.query_battery()
    assert isinstance(low, float) and low < 0.3

    await trio.sleep(FAKE_DRAIN_SECONDS * 0.3)
    charging = await conn.query_battery()
    assert charging == "charging"

    nursery.cancel_scope.cancel()


def test_keep_awake_handles_disabled_and_missing_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    with keep_awake(enabled=False):
        pass

    def fail_popen(*args, **kwargs):
        raise FileNotFoundError("no inhibitor")

    monkeypatch.setattr(subprocess, "Popen", fail_popen)
    with keep_awake(enabled=True):
        pass


def test_stream_stats_tracks_fps_loss_partial_and_skipped() -> None:
    stats = StreamStats(window=2.0)
    asm = FrameAssembler(min_completeness=0.75, stats=stats)

    # Frame 0: complete (4/4 parts) at t=0.0
    for p in range(4):
        asm.push(make_packet(0, p, 4, b"x"), now=0.0)
    # Frame 1: completely lost (0/4 parts)
    # Frame 2: partial (3/4 parts) flushed when frame 3 arrives at t=0.5
    for p in range(3):
        asm.push(make_packet(2, p, 4, b"x"), now=0.45)
    asm.push(make_packet(3, 0, 4, b"x"), now=0.5)
    # Frame 3: complete (4/4 parts) at t=0.5
    for p in range(1, 4):
        asm.push(make_packet(3, p, 4, b"x"), now=0.5)

    snap = stats.snapshot(now=1.0)
    # 3 shown frames (0, 2, 3) over elapsed 1.0s -> 3.0 fps; 1 partial (2), 1 dropped (1).
    assert snap.fps == pytest.approx(3.0)
    assert snap.partial_frames == 1
    assert snap.dropped_frames == 1
    # Received 4 + 0 + 3 + 4 = 11 out of 16 expected parts -> 5/16 loss.
    assert snap.packet_loss == pytest.approx(5 / 16)


def test_draw_debug_hud_renders_signal_dot() -> None:
    canvas = np.zeros((480, 480, 3), dtype=np.uint8)
    snap = StreamSnapshot(
        fps=18.5, packet_loss=0.25, partial_frames=1, dropped_frames=2
    )
    draw_debug_hud(
        canvas,
        snap,
        rotation=90,
        rotation_lock=True,
        mirror=True,
        min_completeness=0.85,
        rssi_dbm=-65,
    )
    # High packet loss (>= 20%) draws a red indicator dot (60, 60, 255) BGR.
    assert np.any(np.all(canvas == (60, 60, 255), axis=2))
