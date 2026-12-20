"""Utility functions for building packet generators."""

import datetime as dt
import errno
import io
import logging
import os
import socket
import stat
import tempfile
import time
from contextlib import AbstractContextManager
from functools import singledispatch
from os import PathLike
from pathlib import Path
from typing import BinaryIO, Protocol, TypeGuard

logger = logging.getLogger(__name__)


class BinaryReader(Protocol):
    """A blocking binary source. A short read is valid and empty bytes signal EOF."""

    def read(self, size: int, /) -> bytes: ...


class OpenablePath(Protocol):
    """A path with an opener that need not expose a local filesystem name."""

    def open(self, mode: str, /) -> AbstractContextManager[BinaryIO]: ...

    def joinpath(self, *parts: str) -> "OpenablePath": ...


def _has_path_opener(source: object) -> TypeGuard[OpenablePath]:
    return callable(getattr(source, "open", None)) and callable(getattr(source, "joinpath", None))


@singledispatch
def _read_packet_file(packet_file) -> bytes | BinaryReader | socket.socket:
    """Read a packet file or file-like object and return an object suitable for passing to a generator.

    Specifically this function prepares the input for use with _setup_binary_reader.

    Parameters
    ----------
    packet_file : Union[str, PathLike, OpenablePath, BinaryReader, socket.socket, bytes]

    Notes
    -----
    This function handles strings and pathlike objects but it reads the full file into memory for the generator.
    This alleviates the need for generators to internally handle opening and closing files.
    For a more memory efficient approach, pass an opened file object.
    """
    if isinstance(packet_file, socket.socket) or (
        callable(getattr(packet_file, "read", None)) and not isinstance(packet_file, io.TextIOBase)
    ):
        return packet_file
    if _has_path_opener(packet_file):
        with packet_file.open("rb") as f:
            return f.read()
    raise OSError(f"Unable to open and read packet_file type: {type(packet_file)}")


@_read_packet_file.register
def _read_packet_file_bytes(packet_file: bytes) -> bytes:
    """bytes input, return as-is."""
    return packet_file


@_read_packet_file.register
def _read_packet_file_str(packet_file: str) -> bytes:
    """String file path, open and read bytes."""
    with open(packet_file, "rb") as f:
        return f.read()


@_read_packet_file.register
def _read_packet_file_path(packet_file: Path) -> bytes:
    """Path file path, open and read bytes.

    Notes
    -----
    This is a bit inefficient as we have to read the entire file into memory, but it does ensure we close the file after reading.
    """
    with packet_file.expanduser().open("rb") as f:
        return f.read()


@_read_packet_file.register
def _read_packet_file_pathlike(packet_file: PathLike) -> bytes | BinaryReader:
    """Use a path's own opener so its close hook can release any local cache."""
    if isinstance(packet_file, (io.BufferedIOBase, io.RawIOBase)):
        # Explicitly prefer an open handle regardless of the order of its base classes.
        return packet_file
    opener = getattr(packet_file, "open", None)
    if callable(opener):
        with opener("rb") as f:
            return f.read()
    with open(packet_file, "rb") as f:
        return f.read()


@singledispatch
def _setup_binary_reader(binary_data, buffer_read_size_bytes=None) -> tuple:
    """Helper to set up reading from binary_data (file, socket, bytes) for a packet generator.

    Parameters
    ----------
    binary_data : Union[BinaryReader, socket.socket, bytes]
        The binary data source to read from.
    buffer_read_size_bytes : Optional[int]
        The number of bytes to read at a time from the source. If None, defaults to a sensible value based on the type of source.

    Returns
    -------
    read_buffer, total_length_bytes, read_bytes_from_source, buffer_read_size_bytes

    Notes
    -----
    This function does not handle pathlike objects. It expects objects to be opened and readable already.
    """
    read = getattr(binary_data, "read", None)
    if not callable(read):
        raise OSError(f"Unrecognized data source: {binary_data}")

    def read_binary(size: int) -> bytes:
        # Validate the actual read. Probing with read(0) is not supported by every stream.
        chunk = read(size)
        if not isinstance(chunk, bytes):
            raise OSError("Packet data must be read in binary mode. Expected read(n) to return bytes.")
        return chunk

    total_length_bytes = None
    seekable = getattr(binary_data, "seekable", None)
    seek = getattr(binary_data, "seek", None)
    if callable(seekable) and callable(seek):
        try:
            measure = seekable() and not _is_pipe(binary_data)
            if measure:
                total_length_bytes = seek(0, io.SEEK_END)
        except (io.UnsupportedOperation, NotImplementedError):
            # Some streams support absolute seeks but cannot seek relative to EOF.
            pass
        else:
            if measure:
                seek(0, io.SEEK_SET)

    # Only standard files are guaranteed to accept -1 for an unbounded read.
    standard_file = total_length_bytes is not None and isinstance(binary_data, (io.BufferedIOBase, io.RawIOBase))
    if buffer_read_size_bytes is None:
        buffer_read_size_bytes = -1 if standard_file else 4096

    logger.info("Creating packet generator from a reader. Total length in bytes: %s", total_length_bytes)
    reader = read if standard_file else read_binary
    return b"", total_length_bytes, reader, buffer_read_size_bytes


def _is_pipe(reader: object) -> bool:
    # Windows pipe descriptors can report seek support, and wrappers can forward that claim.
    try:
        fileno = getattr(reader, "fileno", None)
        # A spooled file's fileno() forces a disk rollover, even when forwarded by a wrapper.
        if not callable(fileno) or isinstance(getattr(fileno, "__self__", None), tempfile.SpooledTemporaryFile):
            return False
        fd = fileno()
    except (AttributeError, NotImplementedError, TypeError, ValueError):
        # Includes io.UnsupportedOperation and wrappers delegating to a reader without fileno.
        return False
    except OSError as exc:
        # A failed rollover can leave the reader empty. Preserve the underlying I/O error.
        if exc.errno not in (None, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        return False
    try:
        return stat.S_ISFIFO(os.fstat(fd).st_mode)
    except (OSError, OverflowError, TypeError, ValueError):
        return False


@_setup_binary_reader.register
def _setup_binary_reader_socket(binary_data: socket.socket, buffer_read_size_bytes=None) -> tuple:
    """Set up a binary reader from a socket object."""
    read_buffer = b""
    total_length_bytes = None  # We don't know how long it is
    if buffer_read_size_bytes is None:
        # Default to 4096 bytes from a socket
        buffer_read_size_bytes = 4096
    read_bytes_from_source = binary_data.recv
    logger.info("Creating packet generator to read from a socket. Total length to parse is unknown.")
    return read_buffer, total_length_bytes, read_bytes_from_source, buffer_read_size_bytes


@_setup_binary_reader.register
def _setup_binary_reader_bytes(binary_data: bytes, buffer_read_size_bytes=None) -> tuple:
    """Set up a binary reader from a bytes object."""
    read_buffer = b""
    read_buffer = binary_data
    total_length_bytes = len(read_buffer)

    def read_bytes_from_source(size: int) -> bytes:
        """No data to read, we've filled the read_buffer already."""
        return b""

    logger.info(f"Creating packet generator from a bytes object. Total length is {total_length_bytes} bytes")
    return read_buffer, total_length_bytes, read_bytes_from_source, buffer_read_size_bytes


@_setup_binary_reader.register
def _setup_binary_reader_textio(binary_data: io.TextIOBase, buffer_read_size_bytes=None):
    """Informative error if someone tries to pass a text file."""
    raise OSError("Packet data file opened in TextIO mode. You must open packet data in binary mode.")


def _print_progress(
    *,
    current_bytes: int,
    total_bytes: int | None,
    start_time_ns: int,
    current_packets: int,
    end: str = "\r",
    log: bool = False,
):
    """Prints a progress bar for a packet generator, including statistics on parsing rate.

    Parameters
    ----------
    current_bytes : int
        Number of bytes parsed so far.
    total_bytes : Optional[int]
        Number of total bytes to parse, if known. None otherwise.
    current_packets : int
        Number of packets parsed so far.
    start_time_ns : int
        Start time on system clock, in nanoseconds.
    end : str
        Print function end string. Default is `\\r` to create a dynamically updating loading bar.
    log : bool
        If True, log the progress bar at INFO level.
    """
    progress_char = "="
    bar_length = 20

    percentage: str | int
    if total_bytes == 0:
        percentage, progress = 100, bar_length
    elif total_bytes is not None:
        percentage = int((current_bytes / total_bytes) * 100)  # Percent Completed Calculation
        progress = int((bar_length * current_bytes) / total_bytes)  # Progress Done Calculation
    else:
        percentage = "???"
        progress = 0

    # Fast calls initially on Windows can result in a zero elapsed time
    elapsed_ns = max(time.time_ns() - start_time_ns, 1)
    delta = dt.timedelta(microseconds=elapsed_ns / 1e3)
    kbps = int(current_bytes * 8e6 / elapsed_ns)  # 8 bits per byte, 1E9 s per ns, 1E3 bits per kb
    pps = int(current_packets * 1e9 / elapsed_ns)
    info_str = (
        f"[Elapsed: {delta}, Parsed {current_bytes} bytes ({current_packets} packets) at {kbps}kb/s ({pps}pkts/s)]"
    )
    loadbar = f"Progress: [{progress * progress_char:{bar_length}}]{percentage}% {info_str}"
    print(loadbar, end=end)
    if log:
        logger.info(loadbar)
