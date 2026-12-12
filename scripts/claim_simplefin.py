"""Claim a SimpleFIN Setup Token and store the Access URL outside the repo."""

import argparse
import base64
import pathlib
import sys
import urllib.error
import urllib.request

DEFAULT_SECRET_PATH = pathlib.Path.home() / ".bestcard" / "simplefin_access_url.txt"


def claim_setup_token(setup_token: str) -> str:
    """Decode a Base64 SimpleFIN Setup Token and POST to claim the Access URL."""
    raw = setup_token.strip()
    if not raw:
        raise ValueError("Setup token is empty.")
    try:
        claim_url = base64.b64decode(raw).decode("utf-8").strip()
    except Exception as exc:
        raise ValueError(f"Could not Base64-decode setup token: {exc}") from exc

    if not claim_url.startswith("https://"):
        raise ValueError("Decoded claim URL must start with https://")

    req = urllib.request.Request(
        claim_url,
        data=b"",
        method="POST",
        headers={
            "User-Agent": "BestCardAudit/1.0",
            "Accept": "*/*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            access_url = resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"SimpleFIN claim failed (HTTP {exc.code}): {body or exc.reason}"
        ) from exc

    if not access_url.startswith("https://"):
        raise RuntimeError("Unexpected response from SimpleFIN claim endpoint.")
    return access_url


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Claim a single-use SimpleFIN Setup Token and save the Access URL."
    )
    parser.add_argument(
        "token",
        nargs="?",
        help="Base64 Setup Token from SimpleFIN Bridge (or pass via stdin).",
    )
    parser.add_argument(
        "--out",
        type=pathlib.Path,
        default=DEFAULT_SECRET_PATH,
        help=f"Output file outside the git repo (default: {DEFAULT_SECRET_PATH})",
    )
    args = parser.parse_args()

    token = args.token if args.token else sys.stdin.read().strip()
    access_url = claim_setup_token(token)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(access_url + "\n", encoding="utf-8")
    print(f"Saved SimpleFIN Access URL to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
