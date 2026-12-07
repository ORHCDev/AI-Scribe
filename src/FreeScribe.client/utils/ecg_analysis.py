"""
"ECG Analysis" prompt: a PNG, JPEG or PDF ECG is converted to JPEG image(s) and sent to the
multimodal LLM for interpretation. The LLM is served by KoboldCpp, so the request uses its
OpenAI-style /chat/completions endpoint with image content parts (base64 data URLs).

Nothing is sent to Oscar: the analysis is only shown in the result box.
"""

import base64
import io
import os

from PIL import Image

try:
    from pdf2image import convert_from_path
except ImportError:
    convert_from_path = None


ECG_ANALYSIS_PROMPT = "ECG Analysis"
PROMPT_SECTION = "Prompt"

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg")
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS + (".pdf",)

PDF_DPI = 200
JPEG_QUALITY = 90

DEFAULT_PROMPT = """You are a cardiologist interpreting an ECG image for another clinician. The image is a
scan or photograph of an ECG (most often a standard 12-lead ECG, sometimes a rhythm strip).

Read the tracing in front of you and report, using plain text with these headings:
- Quality and calibration: paper speed, gain/calibration, and whether the tracing is readable.
- Rate: the ventricular rate (and atrial rate if different).
- Rhythm: sinus or not, and any arrhythmia.
- Axis: QRS axis.
- Intervals: PR, QRS, and QT/QTc.
- Morphology: QRS morphology, hypertrophy, conduction blocks.
- ST segments and T waves: describe each lead that is abnormal; say which leads are affected.
- Impression: a short numbered list of the main findings in order of importance.
- Recommendations: reasonable next steps for the clinician, if any.

Rules:
- Use only what is visible in the image. Never guess or invent a value, lead or finding.
- If a lead, interval or calibration cannot be seen, say so instead of estimating.
- If the image is not an ECG, say that and stop.
- This is decision support only, not a final diagnosis; the clinician must review the tracing.
"""


def build_message_content(prompt: str, data_urls: list[str]) -> list[dict]:
    """OpenAI-style message content for a text prompt plus JPEG image data URLs.

    KoboldCpp accepts this multimodal ``content`` array on its /chat/completions endpoint.
    """
    content = [{"type": "text", "text": prompt}]
    content.extend(
        {"type": "image_url", "image_url": {"url": data_url}}
        for data_url in data_urls
    )
    return content


def to_data_url(jpeg_bytes: bytes) -> str:
    """A JPEG as a base64 ``data:`` URL for the image_url content part."""
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")


def _to_rgb(image: Image.Image) -> Image.Image:
    """Returns an RGB copy, flattening transparency onto a white background."""
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def image_to_jpeg_bytes(image: Image.Image, quality: int = JPEG_QUALITY) -> bytes:
    """Encodes a PIL image as JPEG bytes (RGB, white background for transparency)."""
    output = io.BytesIO()
    _to_rgb(image).save(output, format="JPEG", quality=quality, optimize=True)
    return output.getvalue()


def load_images_as_jpeg(file_path: str) -> list[bytes]:
    """Converts a PNG/JPEG/PDF ECG file into a list of JPEG images (one per PDF page).

    Raises:
        ValueError: the file type is not supported.
        RuntimeError: PDF support is unavailable, or the file cannot be opened.
    """
    suffix = os.path.splitext(file_path)[1].lower()

    if suffix == ".pdf":
        if convert_from_path is None:
            raise RuntimeError("PDF support requires pdf2image and poppler. Use a PNG or JPEG instead.")
        try:
            pages = convert_from_path(file_path, dpi=PDF_DPI)
        except Exception as e:
            raise RuntimeError(f"Could not convert the PDF to images: {e}") from e
        if not pages:
            raise RuntimeError("The PDF has no pages.")
        return [image_to_jpeg_bytes(page) for page in pages]

    if suffix in IMAGE_EXTENSIONS:
        try:
            with Image.open(file_path) as image:
                image.load()
                return [image_to_jpeg_bytes(image)]
        except Exception as e:
            raise RuntimeError(f"Could not read the image: {e}") from e

    raise ValueError(
        f"Unsupported file type '{suffix or '(none)'}'. Use a PNG, JPEG or PDF file."
    )
