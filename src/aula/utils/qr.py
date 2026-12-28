"""Show the MitID QR codes in a terminal during app login."""

import asyncio
import copy
import functools
import io
import shutil
import sys

import click
import qrcode

_QR_FRAME_SECONDS = 1.0
_QR_FIRST_FRAME_SECONDS = 2.0
_QR_STANDARD_BORDER = 4
# Themes remap the first 16 palette colors, so take white and black from above them.
_PALETTE_WHITE = 231
_PALETTE_BLACK = 16
_DEFAULT_HEADER = (
    "Scan with your MitID app: open it, start the QR scanner, and hold the\n"
    "camera steady on the code below. The code comes in two halves that take\n"
    "turns in the same spot, so keep the phone still until the app has read\n"
    "both. It stays quiet until then, and asks you to approve the login once\n"
    "it has them."
)
_DEFAULT_PART_LABEL = "QR code {part} of 2:"
_DEFAULT_DONE_MESSAGE = "Codes read. Approve the login in your MitID app."


def _frame_seconds(index: int) -> float:
    """How long one half stays up; the first gets longer, before any movement."""
    return _QR_FIRST_FRAME_SECONDS if index == 0 else _QR_FRAME_SECONDS


@functools.cache
def _terminal_draws_blocks() -> bool:
    """Whether stdout can encode the block characters QR art is drawn with."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "█".encode(encoding)
    except UnicodeEncodeError, LookupError:
        return False
    return True


def _stdout_is_tty() -> bool:
    try:
        return sys.stdout.isatty()
    except ValueError:
        return False


def _render_qr(qr: qrcode.QRCode, other_lines: int = 0) -> str:
    """Render one QR code as terminal text that leaves room for ``other_lines``."""
    if not _terminal_draws_blocks():
        return "\n".join("".join("##" if cell else "  " for cell in row) for row in qr.get_matrix())
    if _stdout_is_tty():
        return _render_colored_qr(_widen_border(qr, other_lines))
    out = io.StringIO()
    qr.print_ascii(out=out, invert=True)
    return out.getvalue().rstrip("\n")


def _widen_border(qr: qrcode.QRCode, other_lines: int) -> qrcode.QRCode:
    """Copy the code with the widest border, up to the standard's, that fits the window."""
    window = shutil.get_terminal_size()
    room = min(2 * (window.lines - other_lines) - 1, window.columns)
    widened = copy.copy(qr)
    widened.border = min(max((room - qr.modules_count) // 2, 1), _QR_STANDARD_BORDER)
    return widened


def _render_colored_qr(qr: qrcode.QRCode) -> str:
    """Render two rows of the code per line, with background colors that fill the line."""
    rows = qr.get_matrix()
    rows.append([False] * len(rows[0]))
    return "\n".join(
        "".join(map(_color_cell, upper, lower, strict=True)) + "\x1b[0m"
        for upper, lower in zip(rows[::2], rows[1::2], strict=True)
    )


def _color_cell(upper: bool, lower: bool) -> str:
    background = f"\x1b[48;5;{_PALETTE_BLACK if upper else _PALETTE_WHITE}m"
    if upper == lower:
        return f"{background} "
    return f"{background}\x1b[38;5;{_PALETTE_BLACK if lower else _PALETTE_WHITE}m▄"


class TerminalQRDisplay:
    """Alternate the two QR halves in one spot, the way mitid.dk animates them.

    The MitID app has to read both halves, so they take turns in place instead
    of scrolling past each other. Pass ``show`` as ``on_qr_codes`` and ``done``
    as ``on_qr_done`` to ``authenticate()``, and call ``stop`` when it returns.

    ``header``, ``part_label`` (``{part}`` becomes 1 or 2) and ``done_message``
    replace the English text; ``None`` prints nothing in that place.
    """

    def __init__(
        self,
        *,
        header: str | None = _DEFAULT_HEADER,
        part_label: str | None = _DEFAULT_PART_LABEL,
        done_message: str | None = _DEFAULT_DONE_MESSAGE,
    ) -> None:
        self._header = header
        self._header_lines = [*header.splitlines(), ""] if header else []
        self._part_label = part_label
        self._done_message = done_message
        #: The pair on screen; empty when nothing is shown.
        self._frames: list[str] = []
        self._task: asyncio.Task[None] | None = None
        self._drawn_lines = 0

    def show(self, qr1: qrcode.QRCode, qr2: qrcode.QRCode) -> None:
        """Take a fresh pair of codes and keep them on screen."""
        cursor_lines = 1
        other_lines = len(self._header_lines) + len(self._label_lines(1)) + cursor_lines
        frames = [_render_qr(qr1, other_lines), _render_qr(qr2, other_lines)]
        is_new_pair = frames != self._frames
        self._frames = frames

        if not _stdout_is_tty():
            if is_new_pair:
                self._print()
            return

        if self._task is None:
            self._task = asyncio.create_task(self._animate())

    def done(self) -> None:
        """The app has read the codes; retire them and say what happens next."""
        if not self._frames:
            return
        self.stop()
        if self._done_message:
            click.echo(self._done_message)

    def stop(self) -> None:
        """Take the codes off the screen, whatever ended the login."""
        self._frames = []
        if self._task is None:
            self._erase()
            return
        self._task.cancel()
        self._task = None
        self._erase()
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()

    def _label_lines(self, part: int) -> list[str]:
        return [self._part_label.format(part=part)] if self._part_label else []

    def _print(self) -> None:
        """Without a terminal to redraw, print the pair as plain lines."""
        if self._header:
            click.echo(self._header)
        for part, frame in enumerate(self._frames, 1):
            click.echo("\n".join(["", *self._label_lines(part), frame]))

    async def _animate(self) -> None:
        """Swap the halves in place until the login moves on."""
        index = 0
        sys.stdout.write("\x1b[?25l")
        while True:
            self._draw(index)
            await asyncio.sleep(_frame_seconds(index))
            index += 1

    def _draw(self, index: int) -> None:
        part = index % len(self._frames)
        lines = [
            *self._header_lines,
            *self._label_lines(part + 1),
            *self._frames[part].splitlines(),
        ]
        # Every frame occupies the same rows, so the codes never shift as they swap.
        tallest = max(len(frame.splitlines()) for frame in self._frames)
        height = tallest + len(self._header_lines) + len(self._label_lines(1))
        lines += [""] * (height - len(lines))

        if self._drawn_lines:
            sys.stdout.write(f"\x1b[{self._drawn_lines}A\x1b[J")
        for line in lines:
            sys.stdout.write(f"\x1b[2K{line}\n")
        sys.stdout.flush()
        self._drawn_lines = len(lines)

    def _erase(self) -> None:
        if not self._drawn_lines:
            return
        sys.stdout.write(f"\x1b[{self._drawn_lines}A")
        sys.stdout.write("\x1b[2K\n" * self._drawn_lines)
        sys.stdout.write(f"\x1b[{self._drawn_lines}A")
        sys.stdout.flush()
        self._drawn_lines = 0
