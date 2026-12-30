"""Make a printable signup QR code for one cafe.

Usage:  python make_qr.py brew-house
"""

import argparse
import os
import re
from pathlib import Path

import qrcode
from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).parent
OUTPUT_DIR = PROJECT_DIR / "output_qr"


def cafe_slug_type(value: str) -> str:
    """Accept only the slugs main.py serves, so we never print a dead QR code."""
    reserved = ("docs", "redoc", "review", "dashboard", "api")  # used by the app
    if value in reserved or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", value):
        raise argparse.ArgumentTypeError(
            "use lowercase letters, numbers and single hyphens, e.g. brew-house"
        )
    return value


def qr_image(url: str):
    """A printable QR code picture for one web address."""
    qr = qrcode.QRCode(
        # High correction: still scans with up to about 30% of the code damaged.
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=12,  # pixels per square
        border=4,     # white margin in squares; scanners need at least 4
    )
    qr.add_data(url)
    qr.make(fit=True)  # pick the smallest QR version that fits the URL
    return qr.make_image(fill_color="black", back_color="white")


def make_qr(cafe_slug: str):
    """Save the QR code PNG and return (file path, encoded URL)."""
    load_dotenv(PROJECT_DIR / ".env")
    base_url = (os.getenv("BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    # Without http(s):// a phone may treat the code as plain text, not a link.
    if not re.match(r"https?://", base_url, re.IGNORECASE):
        raise ValueError(f"BASE_URL must start with http:// or https://, not {base_url!r}")
    url = f"{base_url}/{cafe_slug}"

    OUTPUT_DIR.mkdir(exist_ok=True)
    path = OUTPUT_DIR / f"{cafe_slug}_qr.png"
    qr_image(url).save(path)
    return path, url


def main():
    parser = argparse.ArgumentParser(description="Make a signup QR code for a cafe.")
    parser.add_argument("cafe_slug", type=cafe_slug_type, help="e.g. brew-house")
    args = parser.parse_args()

    try:
        path, url = make_qr(args.cafe_slug)
    except ValueError as error:
        parser.error(str(error))
    print(f"Saved:   {path}")
    print(f"Encodes: {url}")


if __name__ == "__main__":
    main()
