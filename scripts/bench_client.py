"""File mailbox for a single synthetic trial, no network or host commands."""
import argparse
import json
import os
from pathlib import Path
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["propose", "correct", "apply"])
    parser.add_argument("note", nargs="?", default="")
    args = parser.parse_args()
    if args.action != "apply" and not args.note.strip():
        parser.error("Provide a short implementation or correction note")
    if len(args.note) > 1200:
        parser.error("Maximum note length is 1200 characters")
    pending, answer = Path(".request.json"), Path(".response.json")
    if pending.exists() or answer.exists():
        raise SystemExit("Previous request still present")
    tmp = Path(".request.tmp")
    tmp.write_text(json.dumps(vars(args)))
    os.replace(tmp, pending)
    for _ in range(2520):
        if answer.is_file():
            reply = json.loads(answer.read_text())
            answer.unlink()
            print(reply["message"])
            return int(reply["failed"])
        time.sleep(0.25)
    raise SystemExit("Trial mailbox timed out")


if __name__ == "__main__":
    raise SystemExit(main())
