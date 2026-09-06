"""Wire protocol shared by the Mini-KVM remote host and client.

The protocol intentionally carries semantic keyboard and mouse state instead of
raw firmware commands.  This keeps the remote endpoint from exposing MCU reset
and other privileged device commands.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from enum import IntEnum

MAGIC = b"MKVR"
VERSION = 1
MAX_TOKEN_BYTES = 128
MAX_FRAGMENT_COUNT = 2048
MAX_FRAME_BYTES = 2 * 1024 * 1024
DEFAULT_DATAGRAM_BYTES = 1200

_HEADER = struct.Struct("!4sBBI")
_WELCOME = struct.Struct("!HHB")
_SEQUENCE = struct.Struct("!I")
_KEYBOARD = struct.Struct("!IB6B")
_MOUSE_ABS = struct.Struct("!IBHHb")
_MOUSE_REL = struct.Struct("!IBbbb")
_VIDEO_H264 = struct.Struct("!IIHHQB")
_VIDEO_FEC = struct.Struct("!IIIHHHQB")
_VIDEO_H264_TIMED = struct.Struct("!IIHHQQB")
_VIDEO_FEC_TIMED = struct.Struct("!IIIHHHQQB")
_PING = struct.Struct("!Q")
_TIME_SYNC_REPLY = struct.Struct("!QQQ")
_CAPABILITIES = struct.Struct("!I")
_VIDEO_FEEDBACK = struct.Struct("!HHH")
_MIC_START = struct.Struct("!IIHBB")
_MIC_DATA = struct.Struct("!IIQ")
_MIC_STOP = struct.Struct("!I")
_MIC_STATUS = struct.Struct("!IB")

CAPABILITY_MICROPHONE_UPLINK = 1 << 1
CAPABILITY_VIDEO_FEEDBACK = 1 << 2
CAPABILITY_H264 = 1 << 3
CAPABILITY_AUDIO_DOWNLINK = 1 << 4
CAPABILITY_VIDEO_FEC = 1 << 5
CAPABILITY_VIDEO_STAGE_TIMING = 1 << 6

VIDEO_FEEDBACK_UNKNOWN = 0xFFFF

MIC_SAMPLE_RATE = 48_000
MIC_CHANNELS = 1
MIC_CODEC_PCM_S16LE = 1
MIC_SAMPLES_PER_PACKET = 480
MIC_PCM_BYTES = 960
MAX_MIC_STATUS_MESSAGE_BYTES = 256


class ProtocolError(ValueError):
    """Raised when an incoming datagram does not match the protocol."""


class PacketType(IntEnum):
    HELLO = 1
    WELCOME = 2
    HEARTBEAT = 3
    PING = 4
    PONG = 5
    CAPABILITIES = 6
    TIME_SYNC = 7
    TIME_SYNC_REPLY = 8
    KEYBOARD = 10
    MOUSE_ABS = 11
    MOUSE_REL = 12
    RELEASE_ALL = 13
    MIC_START = 22
    MIC_DATA = 23
    MIC_STOP = 24
    MIC_STATUS = 25
    VIDEO_FEEDBACK = 26
    VIDEO_H264 = 27
    KEYFRAME_REQUEST = 28
    AUDIO_DATA = 29
    BYE = 30
    ERROR = 31
    VIDEO_FEC = 32
    VIDEO_H264_TIMED = 33
    VIDEO_FEC_TIMED = 34


@dataclass(frozen=True)
class Packet:
    kind: PacketType
    session: int
    payload: bytes


def pack_packet(kind: PacketType, session: int = 0, payload: bytes = b"") -> bytes:
    if not 0 <= session <= 0xFFFFFFFF:
        raise ValueError("session must fit in uint32")
    return _HEADER.pack(MAGIC, VERSION, int(kind), session) + payload


def unpack_packet(datagram: bytes) -> Packet:
    if len(datagram) < _HEADER.size:
        raise ProtocolError("datagram is shorter than the header")
    magic, version, raw_kind, session = _HEADER.unpack_from(datagram)
    if magic != MAGIC:
        raise ProtocolError("invalid magic")
    if version != VERSION:
        raise ProtocolError(f"unsupported protocol version: {version}")
    try:
        kind = PacketType(raw_kind)
    except ValueError as error:
        raise ProtocolError(f"unknown packet type: {raw_kind}") from error
    return Packet(kind, session, datagram[_HEADER.size :])


def pack_hello(token: str, connection_id: int = 0) -> bytes:
    encoded = token.encode("utf-8")
    if not encoded or len(encoded) > MAX_TOKEN_BYTES:
        raise ValueError(f"token must contain 1..{MAX_TOKEN_BYTES} UTF-8 bytes")
    return pack_packet(PacketType.HELLO, connection_id & 0xFFFFFFFF, encoded)


def unpack_hello(payload: bytes) -> str:
    if not payload or len(payload) > MAX_TOKEN_BYTES:
        raise ProtocolError("invalid token length")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ProtocolError("token is not valid UTF-8") from error


def pack_welcome(session: int, width: int, height: int, max_fps: int) -> bytes:
    width = max(0, min(int(width), 0xFFFF))
    height = max(0, min(int(height), 0xFFFF))
    max_fps = max(1, min(int(max_fps), 0xFF))
    return pack_packet(
        PacketType.WELCOME,
        session,
        _WELCOME.pack(width, height, max_fps),
    )


def unpack_welcome(payload: bytes) -> tuple[int, int, int]:
    if len(payload) != _WELCOME.size:
        raise ProtocolError("invalid welcome payload")
    return _WELCOME.unpack(payload)


def pack_keyboard(session: int, sequence: int, modifiers: int, keys) -> bytes:
    key_list = [int(key) for key in keys]
    if len(key_list) > 6:
        raise ValueError("a keyboard report can contain at most six keys")
    if any(not 0 <= key <= 0xFF for key in key_list):
        raise ValueError("keyboard usage IDs must fit in uint8")
    padded = key_list + [0] * (6 - len(key_list))
    payload = _KEYBOARD.pack(sequence & 0xFFFFFFFF, modifiers & 0xFF, *padded)
    return pack_packet(PacketType.KEYBOARD, session, payload)


def unpack_keyboard(payload: bytes) -> tuple[int, int, tuple[int, ...]]:
    if len(payload) != _KEYBOARD.size:
        raise ProtocolError("invalid keyboard payload")
    sequence, modifiers, *keys = _KEYBOARD.unpack(payload)
    nonzero_keys = tuple(key for key in keys if key)
    if len(nonzero_keys) != len(set(nonzero_keys)):
        raise ProtocolError("keyboard payload contains duplicate keys")
    return sequence, modifiers, nonzero_keys


def pack_mouse_abs(
    session: int,
    sequence: int,
    buttons: int,
    x: int,
    y: int,
    wheel: int = 0,
) -> bytes:
    if not 0 <= x <= 0x7FFF or not 0 <= y <= 0x7FFF:
        raise ValueError("absolute mouse coordinates must be in 0..32767")
    if not -127 <= wheel <= 127:
        raise ValueError("mouse wheel must be in -127..127")
    payload = _MOUSE_ABS.pack(
        sequence & 0xFFFFFFFF,
        buttons & 0x1F,
        x,
        y,
        wheel,
    )
    return pack_packet(PacketType.MOUSE_ABS, session, payload)


def unpack_mouse_abs(payload: bytes) -> tuple[int, int, int, int, int]:
    if len(payload) != _MOUSE_ABS.size:
        raise ProtocolError("invalid absolute mouse payload")
    return _MOUSE_ABS.unpack(payload)


def pack_mouse_rel(
    session: int,
    sequence: int,
    buttons: int,
    dx: int,
    dy: int,
    wheel: int = 0,
) -> bytes:
    if any(not -127 <= value <= 127 for value in (dx, dy, wheel)):
        raise ValueError("relative mouse values must be in -127..127")
    payload = _MOUSE_REL.pack(
        sequence & 0xFFFFFFFF,
        buttons & 0x1F,
        dx,
        dy,
        wheel,
    )
    return pack_packet(PacketType.MOUSE_REL, session, payload)


def unpack_mouse_rel(payload: bytes) -> tuple[int, int, int, int, int]:
    if len(payload) != _MOUSE_REL.size:
        raise ProtocolError("invalid relative mouse payload")
    return _MOUSE_REL.unpack(payload)


def pack_release_all(session: int, sequence: int) -> bytes:
    return pack_packet(
        PacketType.RELEASE_ALL,
        session,
        _SEQUENCE.pack(sequence & 0xFFFFFFFF),
    )


def unpack_sequence(payload: bytes) -> int:
    if len(payload) != _SEQUENCE.size:
        raise ProtocolError("invalid sequence payload")
    return _SEQUENCE.unpack(payload)[0]


def pack_ping(kind: PacketType, session: int, timestamp_ns: int) -> bytes:
    if kind not in (PacketType.PING, PacketType.PONG):
        raise ValueError("ping packet kind must be PING or PONG")
    return pack_packet(kind, session, _PING.pack(timestamp_ns & 0xFFFFFFFFFFFFFFFF))


def unpack_ping(payload: bytes) -> int:
    if len(payload) != _PING.size:
        raise ProtocolError("invalid ping payload")
    return _PING.unpack(payload)[0]


def pack_capabilities(session: int, capabilities: int) -> bytes:
    return pack_packet(
        PacketType.CAPABILITIES,
        session,
        _CAPABILITIES.pack(capabilities & 0xFFFFFFFF),
    )


def unpack_capabilities(payload: bytes) -> int:
    if len(payload) != _CAPABILITIES.size:
        raise ProtocolError("invalid capabilities payload")
    return _CAPABILITIES.unpack(payload)[0]


def pack_time_sync(session: int, client_sent_ns: int) -> bytes:
    return pack_packet(
        PacketType.TIME_SYNC,
        session,
        _PING.pack(client_sent_ns & 0xFFFFFFFFFFFFFFFF),
    )


def unpack_time_sync(payload: bytes) -> int:
    if len(payload) != _PING.size:
        raise ProtocolError("invalid time sync payload")
    return _PING.unpack(payload)[0]


def pack_time_sync_reply(
    session: int,
    client_sent_ns: int,
    host_received_ns: int,
    host_sent_ns: int,
) -> bytes:
    return pack_packet(
        PacketType.TIME_SYNC_REPLY,
        session,
        _TIME_SYNC_REPLY.pack(
            client_sent_ns & 0xFFFFFFFFFFFFFFFF,
            host_received_ns & 0xFFFFFFFFFFFFFFFF,
            host_sent_ns & 0xFFFFFFFFFFFFFFFF,
        ),
    )


def unpack_time_sync_reply(payload: bytes) -> tuple[int, int, int]:
    if len(payload) != _TIME_SYNC_REPLY.size:
        raise ProtocolError("invalid time sync reply payload")
    return _TIME_SYNC_REPLY.unpack(payload)


def _encode_feedback_value(value: float | None, maximum: int) -> int:
    if value is None:
        return VIDEO_FEEDBACK_UNKNOWN
    try:
        number = float(value)
    except (TypeError, ValueError):
        return VIDEO_FEEDBACK_UNKNOWN
    if not math.isfinite(number):
        return VIDEO_FEEDBACK_UNKNOWN
    return max(0, min(round(number), maximum))


def pack_video_feedback(
    session: int,
    network_ms: float | None,
    frame_ms: float | None,
    loss_percent: float | None,
) -> bytes:
    """Pack receiver-side congestion measurements for the video sender."""
    network = _encode_feedback_value(network_ms, VIDEO_FEEDBACK_UNKNOWN - 1)
    frame = _encode_feedback_value(frame_ms, VIDEO_FEEDBACK_UNKNOWN - 1)
    loss_tenths = _encode_feedback_value(
        None if loss_percent is None else float(loss_percent) * 10.0,
        1000,
    )
    return pack_packet(
        PacketType.VIDEO_FEEDBACK,
        session,
        _VIDEO_FEEDBACK.pack(network, frame, loss_tenths),
    )


def unpack_video_feedback(
    payload: bytes,
) -> tuple[float | None, float | None, float | None]:
    if len(payload) != _VIDEO_FEEDBACK.size:
        raise ProtocolError("invalid video feedback payload")
    network, frame, loss_tenths = _VIDEO_FEEDBACK.unpack(payload)
    if loss_tenths != VIDEO_FEEDBACK_UNKNOWN and loss_tenths > 1000:
        raise ProtocolError("invalid video feedback loss")
    return (
        None if network == VIDEO_FEEDBACK_UNKNOWN else float(network),
        None if frame == VIDEO_FEEDBACK_UNKNOWN else float(frame),
        None if loss_tenths == VIDEO_FEEDBACK_UNKNOWN else loss_tenths / 10.0,
    )


def _require_uint(value: int, bits: int, name: str) -> int:
    if not isinstance(value, int) or not 0 <= value < (1 << bits):
        raise ValueError(f"{name} must fit in uint{bits}")
    return value


def pack_mic_start(
    session: int,
    stream_id: int,
    sample_rate: int = MIC_SAMPLE_RATE,
    samples_per_packet: int = MIC_SAMPLES_PER_PACKET,
    channels: int = MIC_CHANNELS,
    codec: int = MIC_CODEC_PCM_S16LE,
) -> bytes:
    """Announce the fixed-format microphone uplink stream."""
    stream_id = _require_uint(stream_id, 32, "stream_id")
    if (
        sample_rate != MIC_SAMPLE_RATE
        or samples_per_packet != MIC_SAMPLES_PER_PACKET
        or channels != MIC_CHANNELS
        or codec != MIC_CODEC_PCM_S16LE
    ):
        raise ValueError("unsupported microphone stream format")
    payload = _MIC_START.pack(
        stream_id,
        sample_rate,
        samples_per_packet,
        channels,
        codec,
    )
    return pack_packet(PacketType.MIC_START, session, payload)


def unpack_mic_start(payload: bytes) -> tuple[int, int, int, int, int]:
    if len(payload) != _MIC_START.size:
        raise ProtocolError("invalid microphone start payload")
    stream_id, sample_rate, samples_per_packet, channels, codec = _MIC_START.unpack(
        payload
    )
    if (
        sample_rate != MIC_SAMPLE_RATE
        or samples_per_packet != MIC_SAMPLES_PER_PACKET
        or channels != MIC_CHANNELS
        or codec != MIC_CODEC_PCM_S16LE
    ):
        raise ProtocolError("unsupported microphone stream format")
    return stream_id, sample_rate, samples_per_packet, channels, codec


def pack_mic_data(
    session: int,
    stream_id: int,
    sequence: int,
    capture_timestamp_ns: int,
    pcm: bytes,
) -> bytes:
    """Pack exactly one 10 ms PCM S16LE microphone block."""
    return _pack_pcm_data(
        PacketType.MIC_DATA,
        session,
        stream_id,
        sequence,
        capture_timestamp_ns,
        pcm,
    )


def _pack_pcm_data(
    packet_type: PacketType,
    session: int,
    stream_id: int,
    sequence: int,
    capture_timestamp_ns: int,
    pcm: bytes,
) -> bytes:
    stream_id = _require_uint(stream_id, 32, "stream_id")
    sequence = _require_uint(sequence, 32, "sequence")
    capture_timestamp_ns = _require_uint(
        capture_timestamp_ns,
        64,
        "capture_timestamp_ns",
    )
    if not isinstance(pcm, bytes) or len(pcm) != MIC_PCM_BYTES:
        raise ValueError(
            f"microphone PCM block must contain exactly {MIC_PCM_BYTES} bytes"
        )
    payload = _MIC_DATA.pack(stream_id, sequence, capture_timestamp_ns) + pcm
    datagram = pack_packet(packet_type, session, payload)
    if len(datagram) >= DEFAULT_DATAGRAM_BYTES:
        raise AssertionError("microphone datagram exceeds the wire size limit")
    return datagram


def unpack_mic_data(payload: bytes) -> tuple[int, int, int, bytes]:
    if len(payload) != _MIC_DATA.size + MIC_PCM_BYTES:
        raise ProtocolError("invalid microphone data payload")
    stream_id, sequence, capture_timestamp_ns = _MIC_DATA.unpack_from(payload)
    return stream_id, sequence, capture_timestamp_ns, payload[_MIC_DATA.size :]


def pack_audio_data(
    session: int,
    stream_id: int,
    sequence: int,
    capture_timestamp_ns: int,
    pcm: bytes,
) -> bytes:
    """Pack one fixed 10 ms mono PCM block from Host to Client."""
    return _pack_pcm_data(
        PacketType.AUDIO_DATA,
        session,
        stream_id,
        sequence,
        capture_timestamp_ns,
        pcm,
    )


def unpack_audio_data(payload: bytes) -> tuple[int, int, int, bytes]:
    """Unpack one Host-to-Client PCM block."""
    return unpack_mic_data(payload)


def pack_mic_stop(session: int, stream_id: int) -> bytes:
    stream_id = _require_uint(stream_id, 32, "stream_id")
    return pack_packet(PacketType.MIC_STOP, session, _MIC_STOP.pack(stream_id))


def unpack_mic_stop(payload: bytes) -> int:
    if len(payload) != _MIC_STOP.size:
        raise ProtocolError("invalid microphone stop payload")
    return _MIC_STOP.unpack(payload)[0]


def pack_mic_status(
    session: int,
    stream_id: int,
    accepted: int | bool,
    message: str = "",
) -> bytes:
    stream_id = _require_uint(stream_id, 32, "stream_id")
    if accepted not in (0, 1):
        raise ValueError("microphone status accepted flag must be 0 or 1")
    if not isinstance(message, str):
        raise TypeError("microphone status message must be a string")
    encoded = message.encode("utf-8")
    if len(encoded) > MAX_MIC_STATUS_MESSAGE_BYTES:
        raise ValueError(
            "microphone status message must contain at most "
            f"{MAX_MIC_STATUS_MESSAGE_BYTES} UTF-8 bytes"
        )
    payload = _MIC_STATUS.pack(stream_id, int(accepted)) + encoded
    return pack_packet(PacketType.MIC_STATUS, session, payload)


def unpack_mic_status(payload: bytes) -> tuple[int, int, str]:
    if (
        not _MIC_STATUS.size
        <= len(payload)
        <= (_MIC_STATUS.size + MAX_MIC_STATUS_MESSAGE_BYTES)
    ):
        raise ProtocolError("invalid microphone status payload")
    stream_id, accepted = _MIC_STATUS.unpack_from(payload)
    if accepted not in (0, 1):
        raise ProtocolError("invalid microphone status accepted flag")
    try:
        message = payload[_MIC_STATUS.size :].decode("utf-8")
    except UnicodeDecodeError as error:
        raise ProtocolError("microphone status message is not valid UTF-8") from error
    return stream_id, accepted, message


def fragment_h264(
    session: int,
    frame_id: int,
    packet_id_start: int,
    capture_timestamp_ns: int,
    access_unit: bytes,
    keyframe: bool,
    datagram_bytes: int = DEFAULT_DATAGRAM_BYTES,
):
    """Yield one H.264 access unit as sequenced low-MTU UDP datagrams."""
    if not access_unit or len(access_unit) > MAX_FRAME_BYTES:
        raise ValueError(f"H.264 frame must contain 1..{MAX_FRAME_BYTES} bytes")
    overhead = _HEADER.size + _VIDEO_H264.size
    chunk_size = int(datagram_bytes) - overhead
    if chunk_size < 256:
        raise ValueError("datagram size is too small")
    fragment_count = (len(access_unit) + chunk_size - 1) // chunk_size
    if fragment_count > MAX_FRAGMENT_COUNT:
        raise ValueError("H.264 frame needs too many fragments")
    flags = 1 if keyframe else 0
    for index in range(fragment_count):
        chunk = access_unit[index * chunk_size : (index + 1) * chunk_size]
        payload = (
            _VIDEO_H264.pack(
                frame_id & 0xFFFFFFFF,
                (packet_id_start + index) & 0xFFFFFFFF,
                index,
                fragment_count,
                capture_timestamp_ns & 0xFFFFFFFFFFFFFFFF,
                flags,
            )
            + chunk
        )
        yield pack_packet(PacketType.VIDEO_H264, session, payload)


def unpack_h264_fragment(
    payload: bytes,
) -> tuple[int, int, int, int, int, bool, bytes]:
    if len(payload) <= _VIDEO_H264.size:
        raise ProtocolError("invalid H.264 fragment")
    frame_id, packet_id, index, count, capture_timestamp_ns, flags = (
        _VIDEO_H264.unpack_from(payload)
    )
    if count == 0 or count > MAX_FRAGMENT_COUNT or index >= count or flags & ~1:
        raise ProtocolError("invalid H.264 fragment metadata")
    return (
        frame_id,
        packet_id,
        index,
        count,
        capture_timestamp_ns,
        bool(flags & 1),
        payload[_VIDEO_H264.size :],
    )


def unpack_timed_h264_fragment(
    payload: bytes,
) -> tuple[int, int, int, int, int, int, bool, bytes]:
    if len(payload) <= _VIDEO_H264_TIMED.size:
        raise ProtocolError("invalid timed H.264 fragment")
    (
        frame_id,
        packet_id,
        index,
        count,
        capture_timestamp_ns,
        encoded_timestamp_ns,
        flags,
    ) = _VIDEO_H264_TIMED.unpack_from(payload)
    if (
        count == 0
        or count > MAX_FRAGMENT_COUNT
        or index >= count
        or encoded_timestamp_ns < capture_timestamp_ns
        or flags & ~1
    ):
        raise ProtocolError("invalid timed H.264 fragment metadata")
    return (
        frame_id,
        packet_id,
        index,
        count,
        capture_timestamp_ns,
        encoded_timestamp_ns,
        bool(flags & 1),
        payload[_VIDEO_H264_TIMED.size :],
    )


def packetize_h264_with_fec(
    session: int,
    frame_id: int,
    packet_id_start: int,
    capture_timestamp_ns: int,
    access_unit: bytes,
    keyframe: bool,
    datagram_bytes: int = DEFAULT_DATAGRAM_BYTES,
    fec_group_size: int = 0,
    encoded_timestamp_ns: int = 0,
) -> list[tuple[bytes, bool]]:
    """Packetize H.264 and optionally add one XOR parity packet per group.

    The boolean marks datagrams that reserve a video packet ID. FEC packets do
    not participate in packet-loss sequence accounting.
    """
    if not access_unit or len(access_unit) > MAX_FRAME_BYTES:
        raise ValueError(f"H.264 frame must contain 1..{MAX_FRAME_BYTES} bytes")
    fec_group_size = max(0, min(int(fec_group_size), 64))
    use_timing = encoded_timestamp_ns > 0
    if encoded_timestamp_ns < 0 or (
        use_timing and encoded_timestamp_ns < capture_timestamp_ns
    ):
        raise ValueError("encoded timestamp precedes capture timestamp")
    if fec_group_size <= 1 and not use_timing:
        return [
            (packet, True)
            for packet in fragment_h264(
                session,
                frame_id,
                packet_id_start,
                capture_timestamp_ns,
                access_unit,
                keyframe,
                datagram_bytes,
            )
        ]

    data_struct = _VIDEO_H264_TIMED if use_timing else _VIDEO_H264
    fec_struct = _VIDEO_FEC_TIMED if use_timing else _VIDEO_FEC
    data_kind = (
        PacketType.VIDEO_H264_TIMED if use_timing else PacketType.VIDEO_H264
    )
    fec_kind = PacketType.VIDEO_FEC_TIMED if use_timing else PacketType.VIDEO_FEC
    overhead = _HEADER.size + max(data_struct.size, fec_struct.size)
    chunk_size = int(datagram_bytes) - overhead
    if chunk_size < 256:
        raise ValueError("datagram size is too small")
    fragment_count = (len(access_unit) + chunk_size - 1) // chunk_size
    if fragment_count > MAX_FRAGMENT_COUNT:
        raise ValueError("H.264 frame needs too many fragments")

    chunks = [
        access_unit[index * chunk_size : (index + 1) * chunk_size]
        for index in range(fragment_count)
    ]
    flags = 1 if keyframe else 0
    packets: list[tuple[bytes, bool]] = []
    fec_enabled = fec_group_size > 1
    group_stride = fec_group_size if fec_enabled else fragment_count
    for group_start in range(0, fragment_count, group_stride):
        group = chunks[group_start : group_start + group_stride]
        for offset, chunk in enumerate(group):
            index = group_start + offset
            metadata = (
                _VIDEO_H264_TIMED.pack(
                    frame_id & 0xFFFFFFFF,
                    (packet_id_start + index) & 0xFFFFFFFF,
                    index,
                    fragment_count,
                    capture_timestamp_ns & 0xFFFFFFFFFFFFFFFF,
                    encoded_timestamp_ns & 0xFFFFFFFFFFFFFFFF,
                    flags,
                )
                if use_timing
                else _VIDEO_H264.pack(
                    frame_id & 0xFFFFFFFF,
                    (packet_id_start + index) & 0xFFFFFFFF,
                    index,
                    fragment_count,
                    capture_timestamp_ns & 0xFFFFFFFFFFFFFFFF,
                    flags,
                )
            )
            packets.append((pack_packet(data_kind, session, metadata + chunk), True))

        if not fec_enabled or len(group) <= 1:
            continue
        parity_value = 0
        for chunk in group:
            parity_value ^= int.from_bytes(chunk, "little")
        parity = parity_value.to_bytes(chunk_size, "little")
        fec_metadata = (
            _VIDEO_FEC_TIMED.pack(
                frame_id & 0xFFFFFFFF,
                packet_id_start & 0xFFFFFFFF,
                len(access_unit),
                group_start,
                len(group),
                chunk_size,
                capture_timestamp_ns & 0xFFFFFFFFFFFFFFFF,
                encoded_timestamp_ns & 0xFFFFFFFFFFFFFFFF,
                flags,
            )
            if use_timing
            else _VIDEO_FEC.pack(
                frame_id & 0xFFFFFFFF,
                packet_id_start & 0xFFFFFFFF,
                len(access_unit),
                group_start,
                len(group),
                chunk_size,
                capture_timestamp_ns & 0xFFFFFFFFFFFFFFFF,
                flags,
            )
        )
        packets.append((pack_packet(fec_kind, session, fec_metadata + parity), False))
    return packets


def unpack_video_fec(
    payload: bytes,
) -> tuple[int, int, int, int, int, int, int, bool, bytes]:
    if len(payload) <= _VIDEO_FEC.size:
        raise ProtocolError("invalid video FEC payload")
    (
        frame_id,
        packet_id_start,
        frame_bytes,
        group_start,
        group_count,
        chunk_size,
        capture_timestamp_ns,
        flags,
    ) = _VIDEO_FEC.unpack_from(payload)
    parity = payload[_VIDEO_FEC.size :]
    fragment_count = (frame_bytes + chunk_size - 1) // chunk_size if chunk_size else 0
    if (
        not 1 <= frame_bytes <= MAX_FRAME_BYTES
        or chunk_size < 256
        or len(parity) != chunk_size
        or fragment_count == 0
        or fragment_count > MAX_FRAGMENT_COUNT
        or group_count <= 1
        or group_count > 64
        or group_start >= fragment_count
        or group_start + group_count > fragment_count
        or flags & ~1
    ):
        raise ProtocolError("invalid video FEC metadata")
    return (
        frame_id,
        packet_id_start,
        frame_bytes,
        group_start,
        group_count,
        chunk_size,
        capture_timestamp_ns,
        bool(flags & 1),
        parity,
    )


def unpack_timed_video_fec(
    payload: bytes,
) -> tuple[int, int, int, int, int, int, int, int, bool, bytes]:
    if len(payload) <= _VIDEO_FEC_TIMED.size:
        raise ProtocolError("invalid timed video FEC payload")
    (
        frame_id,
        packet_id_start,
        frame_bytes,
        group_start,
        group_count,
        chunk_size,
        capture_timestamp_ns,
        encoded_timestamp_ns,
        flags,
    ) = _VIDEO_FEC_TIMED.unpack_from(payload)
    parity = payload[_VIDEO_FEC_TIMED.size :]
    fragment_count = (frame_bytes + chunk_size - 1) // chunk_size if chunk_size else 0
    if (
        not 1 <= frame_bytes <= MAX_FRAME_BYTES
        or chunk_size < 256
        or len(parity) != chunk_size
        or fragment_count == 0
        or fragment_count > MAX_FRAGMENT_COUNT
        or group_count <= 1
        or group_count > 64
        or group_start >= fragment_count
        or group_start + group_count > fragment_count
        or encoded_timestamp_ns < capture_timestamp_ns
        or flags & ~1
    ):
        raise ProtocolError("invalid timed video FEC metadata")
    return (
        frame_id,
        packet_id_start,
        frame_bytes,
        group_start,
        group_count,
        chunk_size,
        capture_timestamp_ns,
        encoded_timestamp_ns,
        bool(flags & 1),
        parity,
    )


def sequence_is_newer(candidate: int, previous: int | None) -> bool:
    if previous is None:
        return True
    distance = (candidate - previous) & 0xFFFFFFFF
    return 0 < distance < 0x80000000


@dataclass
class VideoReassembler:
    """Keep only the newest in-progress video frame to bound latency and memory."""

    frame_id: int | None = None
    fragment_count: int = 0
    fragments: list[bytes | None] = field(default_factory=list)
    received_bytes: int = 0
    fec_frame_bytes: int = 0
    fec_chunk_size: int = 0
    fec_groups: dict[int, tuple[int, bytes]] = field(default_factory=dict)

    def clear(self) -> None:
        self.frame_id = None
        self.fragment_count = 0
        self.fragments.clear()
        self.received_bytes = 0
        self.fec_frame_bytes = 0
        self.fec_chunk_size = 0
        self.fec_groups.clear()

    def _begin(self, frame_id: int, count: int) -> None:
        self.frame_id = frame_id
        self.fragment_count = count
        self.fragments = [None] * count
        self.received_bytes = 0
        self.fec_frame_bytes = 0
        self.fec_chunk_size = 0
        self.fec_groups.clear()

    def _finish_if_complete(self) -> bytes | None:
        if not self.fragments or any(fragment is None for fragment in self.fragments):
            return None
        completed = b"".join(fragment for fragment in self.fragments if fragment)
        if self.fec_frame_bytes:
            completed = completed[: self.fec_frame_bytes]
        self.clear()
        return completed

    def _recover_groups(self) -> None:
        if not self.fec_chunk_size:
            return
        for group_start, (group_count, parity) in tuple(self.fec_groups.items()):
            missing = [
                index
                for index in range(group_start, group_start + group_count)
                if self.fragments[index] is None
            ]
            if len(missing) != 1:
                continue
            recovered = int.from_bytes(parity, "little")
            for index in range(group_start, group_start + group_count):
                chunk = self.fragments[index]
                if chunk is not None:
                    recovered ^= int.from_bytes(chunk, "little")
            missing_index = missing[0]
            expected_size = self.fec_chunk_size
            if missing_index == self.fragment_count - 1:
                expected_size = self.fec_frame_bytes - (
                    missing_index * self.fec_chunk_size
                )
            chunk = recovered.to_bytes(self.fec_chunk_size, "little")[:expected_size]
            self.fragments[missing_index] = chunk
            self.received_bytes += len(chunk)
            del self.fec_groups[group_start]

    def add(
        self,
        frame_id: int,
        index: int,
        count: int,
        chunk: bytes,
    ) -> bytes | None:
        if not chunk or count <= 0 or count > MAX_FRAGMENT_COUNT or index >= count:
            return None
        if self.frame_id is None or sequence_is_newer(frame_id, self.frame_id):
            self._begin(frame_id, count)
        elif frame_id != self.frame_id:
            return None
        elif count != self.fragment_count:
            self.clear()
            return None

        if self.fragments[index] is None:
            self.fragments[index] = chunk
            self.received_bytes += len(chunk)
        if self.received_bytes > MAX_FRAME_BYTES:
            self.clear()
            return None
        self._recover_groups()
        return self._finish_if_complete()

    def add_fec(
        self,
        frame_id: int,
        frame_bytes: int,
        group_start: int,
        group_count: int,
        chunk_size: int,
        parity: bytes,
    ) -> bytes | None:
        fragment_count = (frame_bytes + chunk_size - 1) // chunk_size
        if self.frame_id is None or sequence_is_newer(frame_id, self.frame_id):
            self._begin(frame_id, fragment_count)
        elif frame_id != self.frame_id:
            return None
        elif fragment_count != self.fragment_count:
            self.clear()
            return None
        if (
            not parity
            or len(parity) != chunk_size
            or group_count <= 1
            or group_start + group_count > fragment_count
        ):
            return None
        if self.fec_chunk_size not in (0, chunk_size) or self.fec_frame_bytes not in (
            0,
            frame_bytes,
        ):
            self.clear()
            return None
        self.fec_chunk_size = chunk_size
        self.fec_frame_bytes = frame_bytes
        self.fec_groups[group_start] = (group_count, parity)
        self._recover_groups()
        return self._finish_if_complete()
