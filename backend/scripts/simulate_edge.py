"""Send a device heartbeat and stream local PCM WAV clips as simulated edge events."""

import argparse
import getpass
import os
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("device_id")
    parser.add_argument("wav", nargs="*", type=Path, help="Zero or more local PCM WAV files")
    parser.add_argument("--api", default="http://127.0.0.1:8000/api/v1")
    parser.add_argument("--interval", type=float, default=10, help="Seconds between clips")
    parser.add_argument("--location")
    args = parser.parse_args()
    api = urlsplit(args.api)
    if api.scheme != "https" and not (api.scheme == "http" and api.hostname in {"localhost", "127.0.0.1", "::1"}):
        parser.error("Use an HTTPS API URL for remote devices")
    if args.interval < 0:
        parser.error("--interval must be nonnegative")
    for wav in args.wav:
        if not wav.is_file() or wav.suffix.lower() != ".wav":
            parser.error(f"Expected a local WAV file: {wav}")
    key = os.environ.get("AUDIOGUARD_DEVICE_KEY") or getpass.getpass("Device key: ")
    if not key:
        parser.error("A device key is required")

    try:
        with httpx.Client(base_url=args.api.rstrip("/") + "/", headers={"X-Device-Key": key}, timeout=60) as client:
            resource = f"devices/{quote(args.device_id, safe='')}"
            for index, wav in enumerate(args.wav or [None]):
                if index:
                    time.sleep(args.interval)
                beat = client.post(f"{resource}/heartbeat", json={"health": "HEALTHY"})
                beat.raise_for_status()
                print(f"Heartbeat: {beat.json()['state']}", flush=True)
                if wav is not None:
                    form = {"location": args.location} if args.location else {}
                    with wav.open("rb") as stream:
                        event = client.post(
                            f"{resource}/simulated-edge-audio",
                            data=form,
                            files={"audio": (wav.name, stream, "audio/wav")},
                        )
                    event.raise_for_status()
                    result = event.json()
                    print(
                        f"{wav.name}: {result['eventType']} ({result['confidence']:.0%}), "
                        f"event={result['eventId']}, alert={result['alertId']}",
                        flush=True,
                    )
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"API error {exc.response.status_code}: {exc.response.text}") from None
    except httpx.RequestError as exc:
        raise SystemExit(f"API connection failed: {type(exc).__name__}") from None


if __name__ == "__main__":
    main()
