"""Bounded, metadata-free still images shared by all prompt clients."""

from base64 import b64encode
from dataclasses import dataclass, field
from io import BytesIO
from typing import Literal, cast

from PIL import Image, ImageOps

MAX_IMAGES = 4
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 32_000_000
MAX_EDGE = 2048
MAX_IMAGE_BYTES = 2 * 1024 * 1024
DEFAULT_PROMPT = "Describe what you see."
FORMATS = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/webp": "WEBP",
    "image/gif": "GIF",
}


@dataclass(frozen=True, slots=True)
class PromptImage:
    media_type: Literal["image/png", "image/jpeg"]
    width: int
    height: int
    data: bytes = field(repr=False)

    @property
    def url(self) -> str:
        return f"data:{self.media_type};base64,{b64encode(self.data).decode('ascii')}"

    @property
    def label(self) -> str:
        return f"[Image {self.width}×{self.height} {self.media_type}]"

    @classmethod
    def from_bytes(cls, data: bytes, media_type: str | None = None) -> PromptImage:
        if len(data) > MAX_INPUT_BYTES:
            raise ValueError("Image exceeds 8 MiB")
        try:
            with Image.open(BytesIO(data), formats=tuple(FORMATS.values())) as source:
                if media_type is not None and source.format != FORMATS.get(media_type):
                    raise ValueError("Image does not match its declared type")
                if source.width * source.height > MAX_PIXELS:
                    raise ValueError("Image exceeds 32 megapixels")
                if cast(bool, getattr(source, "is_animated", False)):
                    raise ValueError("Attach a still image instead of an animation")
                source.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
                image = ImageOps.exif_transpose(source).convert("RGBA")
                # Flatten transparency on white and discard metadata, including GPS.
                pixels = Image.new("RGB", image.size, "white")
                pixels.paste(image, mask=image.getchannel("A"))
                if source.format != "JPEG":
                    output = BytesIO()
                    pixels.save(output, "PNG", compress_level=3)
                    if output.tell() <= MAX_IMAGE_BYTES:
                        return cls("image/png", *pixels.size, output.getvalue())
                for quality in (91, 78, 60):
                    output = BytesIO()
                    pixels.save(output, "JPEG", quality=quality)
                    if output.tell() <= MAX_IMAGE_BYTES:
                        return cls("image/jpeg", *pixels.size, output.getvalue())
        except (
            OSError,
            Image.DecompressionBombError,
            SyntaxError,
            EOFError,
            IndexError,
            OverflowError,
        ) as error:
            raise ValueError("Use a valid PNG, JPEG, WebP or still GIF") from error
        raise ValueError("Image is too large. Try a smaller crop.")


def describe(text: str, images: tuple[PromptImage, ...]) -> str:
    return "\n".join((text, *(image.label for image in images)))
