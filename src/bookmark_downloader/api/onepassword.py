"""Reads secrets from 1Password when a setting is an ``op://`` reference.

An unattended server signs in with a 1Password service account. Its token comes
from the ``1password-token`` file in the state folder, or OP_SERVICE_ACCOUNT_TOKEN.
Secrets are only held in memory.
"""

import asyncio
import os
from pathlib import Path

TOKEN_FILE = "1password-token"
TIMEOUT = 60


class OnePasswordError(Exception):
    """1Password could not supply a secret."""


def is_reference(value: str) -> bool:
    return value.startswith("op://")


def _service_account_token(state_dir: Path) -> str:
    path = state_dir / TOKEN_FILE
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        token = os.environ.get("OP_SERVICE_ACCOUNT_TOKEN", "").strip()
    except OSError as e:
        raise OnePasswordError(f"Cannot read {path}: {e.strerror}") from e
    if not token:
        raise OnePasswordError(f"No 1Password service account token. Save it in {path}")
    return token


async def _resolve(token: str, reference: str) -> str:
    from onepassword import Client

    client = await Client.authenticate(
        auth=token, integration_name="X bookmark downloader", integration_version="1.0.0"
    )
    return await client.secrets.resolve(reference)


def read_secret(reference: str, state_dir: Path) -> str:
    """Return the value that ``op://vault/item/field`` points to."""
    token = _service_account_token(state_dir)
    try:
        value = asyncio.run(asyncio.wait_for(_resolve(token, reference), TIMEOUT))
    except ImportError as e:
        raise OnePasswordError(
            "1Password support is not installed. Run: pip install '.[onepassword]'"
        ) from e
    except asyncio.TimeoutError as e:
        raise OnePasswordError(f"1Password did not answer within {TIMEOUT}s") from e
    except Exception as e:  # the SDK raises plain exceptions
        raise OnePasswordError(f"Could not read {reference} from 1Password: {e}") from e
    if not value.strip():
        raise OnePasswordError(f"{reference} is empty in 1Password")
    return value.strip()
