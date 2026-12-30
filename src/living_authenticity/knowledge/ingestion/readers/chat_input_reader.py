from pathlib import Path

from .base_reader import BaseReader


class ChatInputReader(BaseReader):
    """
    Reader for interactive chat and direct text input.

    Reads in-memory text directly or reads text from a file if given a path.
    Contract (Decision 1): strips ONLY a leading UTF-8 BOM (``\\ufeff``) and
    preserves all remaining content verbatim — no whitespace stripping,
    line-ending conversion, Unicode normalization, parsing, cleaning, or
    chunking.
    """

    reader_id: str = "chat_input_reader"
    supported_source_types: tuple[str, ...] = ("chat_input",)

    def read(self, file_path: str) -> str:
        path = Path(file_path)
        with path.open("r", encoding="utf-8-sig") as file:
            return file.read()

    def read_text(self, text: str) -> str:
        """Read in-memory chat input text.

        Strips only a leading UTF-8 BOM (``\\ufeff``); all remaining content
        is returned verbatim without cleaning, normalizing, or parsing.
        """
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if text.startswith("\ufeff"):
            return text[1:]
        return text
