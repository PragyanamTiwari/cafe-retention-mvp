"""Send WhatsApp template messages, either mocked or through Meta's Cloud API.

Settings come from .env (see .env.example).
"""

import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

GRAPH_API_URL = "https://graph.facebook.com/v21.0"

# Must match the language the template was approved in (e.g. "en", "en_US").
TEMPLATE_LANGUAGE = "en"


def normalize_phone_number(number: str) -> str:
    """Return the number as digits with country code, e.g. 919876543210.

    Strips spaces, dashes and a leading "+". A 10-digit number is assumed to be
    Indian and gets the prefix 91; so is an 11-digit number starting with 0.
    """
    cleaned = number.replace(" ", "").replace("-", "").removeprefix("+")
    if len(cleaned) == 11 and cleaned.startswith("0"):
        cleaned = cleaned[1:]
    if len(cleaned) == 10:
        cleaned = "91" + cleaned
    return cleaned


def _print_mock_message(to_number: str, template_name: str, message_text: str) -> None:
    log = "\n".join(
        [
            "",
            "----- WhatsApp (MOCK) -----",
            f"To:       {to_number}",
            f"Template: {template_name}",
            f"Message:  {message_text}",
            "---------------------------",
        ]
    )
    # Some Windows outputs can't show emoji; print "?" instead of crashing.
    encoding = sys.stdout.encoding or "utf-8"
    print(log.encode(encoding, "replace").decode(encoding))


def _send_live_message(to_number: str, template_name: str, message_text: str) -> dict:
    token = os.getenv("WHATSAPP_TOKEN")
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    if not token or not phone_number_id:
        return {
            "status": "failed",
            "to": to_number,
            "error": "WHATSAPP_TOKEN or WHATSAPP_PHONE_NUMBER_ID is missing in .env",
        }

    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "template",
        "template": {
            # The name of a template already approved in Meta WhatsApp Manager.
            "name": template_name,
            "language": {"code": TEMPLATE_LANGUAGE},
            # META TEMPLATE PARAMETERS GO HERE.
            # Each item in "parameters" fills the next placeholder in the
            # template body: the first fills {{1}}, the second {{2}}, and so on.
            # The count must match the approved template exactly.
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        # {{1}}: Meta rejects newlines and tabs inside a
                        # parameter, so collapse all whitespace to single spaces.
                        {"type": "text", "text": " ".join(message_text.split())},
                    ],
                }
            ],
        },
    }

    try:
        response = httpx.post(
            f"{GRAPH_API_URL}/{phone_number_id}/messages",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=10,
        )
        response.raise_for_status()
        reply = response.json()
    except httpx.HTTPStatusError as error:
        # Meta explains what was wrong in the response body.
        return {"status": "failed", "to": to_number, "error": error.response.text}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        # Network problems, timeouts, bad settings, or a reply that isn't JSON.
        return {"status": "failed", "to": to_number, "error": str(error)}

    # "sent" means Meta accepted the request; delivery is not confirmed yet.
    return {"status": "sent", "to": to_number, "response": reply}


def get_mode() -> str:
    """The WHATSAPP_MODE setting, "mock" if unset."""
    return (os.getenv("WHATSAPP_MODE") or "mock").strip().lower()


def send_whatsapp_message(to_number: str, template_name: str, message_text: str) -> dict:
    """Send (or mock) a WhatsApp template message and return the result."""
    to_number = normalize_phone_number(to_number)
    mode = get_mode()

    if mode == "mock":
        _print_mock_message(to_number, template_name, message_text)
        return {"status": "mocked", "to": to_number}
    if mode == "live":
        return _send_live_message(to_number, template_name, message_text)

    # A typo in the setting must not crash signups or look like a successful send.
    error = f"WHATSAPP_MODE must be 'mock' or 'live', not {mode!r}"
    return {"status": "failed", "to": to_number, "error": error}
