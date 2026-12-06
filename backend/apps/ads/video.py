"""Read an MP4's length from its own header, so uploads can be checked without ffmpeg.

MP4, M4V and MOV files are made of boxes (size, type, data). The length is in the
movie header box, moov > mvhd, as duration / timescale. moov can be at the start or
the end of the file, so boxes are skipped with seek() rather than read.
"""
import struct


class VideoError(ValueError):
    pass


def _boxes(f, start: int, end: int | None):
    """Yield (type, data_start, box_end) for the boxes between start and end."""
    pos = start
    while end is None or pos + 8 <= end:
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8:
            return
        size, kind = struct.unpack(">I4s", header)
        data_start = pos + 8
        if size == 1:  # 64-bit size follows
            big = f.read(8)
            if len(big) < 8:
                return
            size = struct.unpack(">Q", big)[0]
            data_start = pos + 16
        elif size == 0:  # runs to the end of the file
            f.seek(0, 2)
            size = f.tell() - pos
        if size < data_start - pos:
            raise VideoError("damaged MP4 box")
        yield kind, data_start, pos + size
        pos += size


def mp4_duration(f) -> float:
    """Length in seconds of an MP4/MOV file object. Raises VideoError if it can't be read."""
    try:
        f.seek(0)
        for kind, data_start, box_end in _boxes(f, 0, None):
            if kind != b"moov":
                continue
            for inner, inner_start, _ in _boxes(f, data_start, box_end):
                if inner != b"mvhd":
                    continue
                f.seek(inner_start)
                version = f.read(1)[0]
                f.read(3)  # flags
                if version == 1:
                    _, _, timescale, duration = struct.unpack(">QQIQ", f.read(28))
                else:
                    _, _, timescale, duration = struct.unpack(">IIII", f.read(16))
                if not timescale:
                    raise VideoError("no timescale")
                return duration / timescale
        raise VideoError("no movie header")
    except (struct.error, IndexError, OSError) as exc:
        raise VideoError(str(exc)) from exc
    finally:
        try:
            f.seek(0)
        except (OSError, ValueError):
            pass
