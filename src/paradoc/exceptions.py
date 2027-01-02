class LatexNotInstalled(Exception):
    pass


class BuildFailed(Exception):
    """Raised at the end of a build that lost part of the document's content.

    The build keeps going when a block fails, a reference resolves to nothing or an image is missing (so
    every problem is reported in one run and the output still shows where each was meant to be), but it must
    not look successful: ``errors`` holds one :class:`BlockError` per problem.
    """

    def __init__(self, errors: "list[BlockError]"):
        self.errors = list(errors)
        lines = "\n".join(f"  - {e.describe()}" for e in self.errors)
        super().__init__(f"{len(self.errors)} part(s) of the document failed to build:\n{lines}")


class BlockError:
    """One part of a document (figure source, plot, reference, image, ...) that failed to build."""

    __slots__ = ("kind", "name", "message")

    def __init__(self, kind: str, name: str, message: str):
        self.kind = kind
        self.name = name
        self.message = message

    def describe(self) -> str:
        return f"{self.kind} {self.name!r}: {self.message}"

    def __repr__(self) -> str:
        return f"BlockError({self.kind!r}, {self.name!r}, {self.message!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, BlockError) and (self.kind, self.name, self.message) == (
            other.kind,
            other.name,
            other.message,
        )

    def __hash__(self) -> int:
        return hash((self.kind, self.name, self.message))


def error_placeholder(kind: str, name: str, message: str) -> str:
    """Markdown that stays visible in every output format (docx, pdf, html, odt) for a failed block.

    Plain bold text plus code spans, so it survives pandoc unchanged -- unlike an HTML comment,
    which pandoc drops from all but HTML output.
    """
    clean = " ".join(str(message).replace("`", "'").split())
    clean_name = str(name).replace("`", "'")
    return f"**[paradoc build error]** {kind} `{clean_name}` failed: `{clean}`"
