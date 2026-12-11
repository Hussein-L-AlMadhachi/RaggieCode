import base64
import io
from pathlib import Path

from .utils import (
    BLUE,
    RESET,
    denial_content,
    is_ignored_by_gitignore,
    is_within_cwd,
    prompt_path_permission,
)


IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
    ".svg", ".tiff", ".tif", ".ico", ".heic", ".heif",
}

# Formats every vision API accepts as-is (the OpenAI image set). Anything
# else is converted to PNG before it reaches the provider: BMP, TIFF, ICO,
# HEIC/HEIF and SVG are rejected by most of them with a 400.
VISION_SAFE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

_MIME_BY_EXTENSION = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".ico": "image/x-icon",
    ".heic": "image/heic",
    ".heif": "image/heif",
}

# OpenAI caps a single inline image at 20 MB; the other providers sit in the
# same range. Base64 adds ~33% on the wire, so a bigger file is rejected.
MAX_IMAGE_BYTES = 20 * 1024 * 1024


def _convert_to_png(image_bytes, suffix):
    """Rasterize a non-vision format to PNG so every provider accepts it.

    Uses Pillow, which handles BMP, TIFF, ICO, WEBP and (with pillow-heif)
    HEIC/HEIF. SVG is vector and cannot be rasterized here, so it is reported
    as unsupported instead of being sent as-is.
    """
    if suffix == ".svg":
        raise ValueError(
            "SVG cannot be sent to a vision API. Rasterize it to PNG first "
            "(e.g. with an image editor or `rsvg-convert -o out.png in.svg`)."
        )
    try:
        from PIL import Image
    except ImportError:
        raise ValueError(
            f"Cannot convert {suffix} to PNG because Pillow is not installed. "
            "Install Pillow or convert the image to PNG/JPEG/WEBP/GIF first."
        )
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            if getattr(img, "is_animated", False):
                img.seek(0)
            frame = img.convert("RGBA")
            buffer = io.BytesIO()
            frame.save(buffer, format="PNG")
            return buffer.getvalue()
    except Exception as err:
        raise ValueError(
            f"Could not convert {suffix} to PNG ({err}). Convert the image to "
            "PNG, JPEG, WEBP or GIF first."
        )


def _tool_result(toolcall_id, content, image_data=None):
    result = {
        "role": "tool",
        "tool_call_id": toolcall_id,
        "content": content,
    }
    if image_data is not None:
        result["image_data"] = image_data
    return result


def handle(arguments, toolcall_id):
    file_path = arguments["file_path"]
    print(f"{BLUE}Reading image {file_path}{RESET}")

    try:
        # Check if the file is outside the current working directory
        if not is_within_cwd(file_path):
            if not prompt_path_permission(
                file_path, "read", "path is outside the current working directory"
            ):
                return _tool_result(
                    toolcall_id,
                    denial_content(
                        "Error: access denied - path is outside the current working directory"
                    ),
                )

        # Check if the file is gitignored
        if is_ignored_by_gitignore(file_path):
            if not prompt_path_permission(file_path, "read", "file is gitignored"):
                return _tool_result(
                    toolcall_id,
                    denial_content("Error: file is gitignored"),
                )

        path = Path(file_path)
        suffix = path.suffix.lower()

        # Check if it's an image file
        if suffix not in IMAGE_EXTENSIONS:
            return _tool_result(
                toolcall_id,
                f"Error: {path.suffix} is not a supported image format. "
                f"Supported formats: {', '.join(sorted(IMAGE_EXTENSIONS))}",
            )

        size = path.stat().st_size
        if size > MAX_IMAGE_BYTES:
            return _tool_result(
                toolcall_id,
                f"Error: image is {size / (1024 * 1024):.1f} MB, which is over "
                f"the {MAX_IMAGE_BYTES // (1024 * 1024)} MB per-image limit that "
                "vision APIs accept. Downscale it first and read it again.",
            )

        with open(file_path, "rb") as f:
            image_data = f.read()

        mime_type = _MIME_BY_EXTENSION.get(suffix, "application/octet-stream")
        converted_from = None
        if suffix not in VISION_SAFE_EXTENSIONS:
            converted_from = mime_type
            image_data = _convert_to_png(image_data, suffix)
            mime_type = "image/png"

        base64_data = base64.b64encode(image_data).decode("utf-8")

        summary = (
            f"Image read successfully. Format: {mime_type}, "
            f"Size: {len(image_data)} bytes"
        )
        if converted_from:
            summary += f" (converted from {converted_from} so the vision API accepts it)"
        summary += ". The image is attached to this message; analyze it now."

        return _tool_result(
            toolcall_id,
            summary,
            {
                "mime_type": mime_type,
                "base64_data": base64_data,
            },
        )

    except FileNotFoundError:
        return _tool_result(toolcall_id, "Error: file not found")
    except IsADirectoryError:
        return _tool_result(toolcall_id, "Error: path is a directory, not an image file")
    except ValueError as err:
        return _tool_result(toolcall_id, f"Error: {err}")
    except OSError as err:
        return _tool_result(toolcall_id, f"Error reading image: {err}")
