"""Packet boundaries and ownership must be independent of how a binary source is read."""

import io
from itertools import islice

import pytest

from space_packet_parser import ccsds_generator, xarr
from space_packet_parser.generators import fixed_length_generator, udp_generator
from space_packet_parser.generators.utils import _read_packet_file

# Unsegmented CCSDS telemetry, APID 1, two data bytes including a line feed.
PACKET = b"\x00\x01\xc0\x00\x00\x01\x0a\x2a"


class ShortReader:
    def __init__(self, data):
        self.body = io.BytesIO(data)
        self.requests = []

    def read(self, n):
        self.requests.append(n)
        return self.body.read(min(n, 3))


@pytest.mark.parametrize("size", [None, 2])
def test_stream_reader(size):
    source = ShortReader(PACKET * 2)
    assert list(ccsds_generator(source, buffer_read_size_bytes=size)) == [PACKET, PACKET]
    assert set(source.requests) == {size or 4096}
    assert not source.body.closed


def test_unseekable_file():
    class Pipe(io.BytesIO):
        def seekable(self):
            return False

        def seek(self, *args):
            raise io.UnsupportedOperation("cannot seek")

    with Pipe(PACKET) as source:
        assert list(ccsds_generator(source)) == [PACKET]
        assert not source.closed


def test_clean_eof_with_prefix():
    assert list(ccsds_generator(ShortReader(b"xy" + PACKET), skip_header_bytes=2)) == [PACKET]
    with pytest.warns(UserWarning, match="header"):
        assert not list(ccsds_generator(ShortReader(b"x"), skip_header_bytes=2))


def test_fixed_length_stream():
    packets = fixed_length_generator(ShortReader(b"abcdefgh"), packet_length_bytes=4)
    assert list(islice(packets, 3)) == [b"abcd", b"efgh"]


@pytest.mark.parametrize("source", [bytes, ShortReader])
def test_incomplete_fixed_length_record(source):
    packets = fixed_length_generator(source(b"abcdef"), packet_length_bytes=4)
    with pytest.warns(UserWarning, match="fixed-length"):
        assert list(islice(packets, 3)) == [b"abcd"]


def test_udp_stream():
    datagram = b"\x00\x01\x00\x02\x00\x09\x00\x00\x0a"
    assert list(udp_generator(ShortReader(datagram))) == [datagram]


def test_text_reader():
    class TextReader:
        def read(self, n):
            return ""

    for source in (TextReader(), io.StringIO("text")):
        with pytest.raises(OSError, match="binary mode"):
            next(ccsds_generator(source))


def test_pathlike_open(tmp_path):
    class RemotePath:
        def __fspath__(self):
            pytest.fail("Opening the local cache path bypasses cleanup")

        def open(self, mode):
            assert mode == "rb"
            self.handle = io.BytesIO(PACKET)
            return self.handle

    class PlainPath:
        def __fspath__(self):
            return str(local)

    local = tmp_path / "packet"
    local.write_bytes(PACKET)
    assert _read_packet_file(PlainPath()) == PACKET
    remote = RemotePath()
    assert _read_packet_file(remote) == PACKET
    assert remote.handle.closed


@pytest.mark.parametrize("reader", [io.BytesIO, ShortReader])
def test_dataset_binary_source(reader, test_data_dir):
    # Two four-byte measurements. A newline is part of the first integer.
    source = reader(b"\x00\x00\x0a\x01\x00\x00\x00\x02")
    result = xarr.create_dataset(
        source,
        test_data_dir / "test_xtce_4byte.xml",
        packet_bytes_generator=fixed_length_generator,
        generator_kwargs={"packet_length_bytes": 4},
        parse_bytes_kwargs={"root_container_name": "PKT_CONTAINER"},
    )
    assert result[0]["PKT_VALUE"].values.tolist() == [2561, 2]
    if isinstance(source, io.BytesIO):
        assert not source.closed


@pytest.mark.parametrize("buffered", [True, False])
def test_dataset_open_binary_handle_with_path(buffered, tmp_path, test_data_dir):
    named_path = tmp_path / "named"
    named_path.write_bytes(b"\x00\x00\x00\x02")
    source_path = tmp_path / "source"
    source_path.write_bytes(b"\x00\x00\x0a\x01")

    class NamedHandle:
        def __fspath__(self):
            return str(named_path)

    class NamedBuffer(NamedHandle, io.BytesIO):
        pass

    class NamedRawFile(NamedHandle, io.FileIO):
        pass

    handle = NamedBuffer(source_path.read_bytes()) if buffered else NamedRawFile(source_path, "rb")
    with handle:
        result = xarr.create_dataset(
            handle,
            test_data_dir / "test_xtce_4byte.xml",
            packet_bytes_generator=fixed_length_generator,
            generator_kwargs={"packet_length_bytes": 4},
            parse_bytes_kwargs={"root_container_name": "PKT_CONTAINER"},
        )
        assert result[0]["PKT_VALUE"].values.tolist() == [2561]
        assert not handle.closed


def test_empty_source_with_progress(capsys):
    assert list(ccsds_generator(io.BytesIO(), show_progress=True)) == []
    assert "100%" in capsys.readouterr().out


def test_end_seek_unsupported():
    class NoEndSeek(io.BytesIO):
        def seek(self, offset, whence=0):
            if whence == io.SEEK_END:
                raise io.UnsupportedOperation
            return super().seek(offset, whence)

    with NoEndSeek(PACKET) as source:
        assert list(ccsds_generator(source)) == [PACKET]


def test_invalid_fixed_length():
    with pytest.raises(ValueError, match="positive"):
        next(fixed_length_generator(b"data", packet_length_bytes=0))
