#!/usr/bin/env python3
"""Generate a VAPID key pair and print it to stdout only."""

from __future__ import annotations

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def generate_key_pair() -> tuple[str, str]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_der = private_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_point = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _base64url(public_point), _base64url(private_der)


def main() -> None:
    public_key, private_key = generate_key_pair()
    print("# Copy these values directly into the backend process environment; do not commit them.")
    print(f"VAPID_PUBLIC_KEY={public_key}")
    print(f"VAPID_PRIVATE_KEY={private_key}")
    print("# Set VAPID_SUBJECT separately to an operator-controlled mailto: or HTTPS contact URI.")


if __name__ == "__main__":
    main()
