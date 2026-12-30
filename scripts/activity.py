"""Observe tool use in a stream without persisting paths, arguments or returned content."""

import json
from collections import Counter
from os.path import normpath


def message_id(event):
    return (event.get("_messageId") or (event.get("message") or {}).get("id")
            or event.get("message_id") or (event.get("providerData") or {}).get("messageId"))


def blocks(event):
    if event["type"] == "function_call":
        yield dict(type="tool_use", name=event["name"], input=event.get("arguments"),
                   id=event.get("call_id"))
    elif event["type"] == "function_call_output":
        yield dict(type="tool_result", tool_use_id=event.get("call_id"),
                   content=event.get("output"), is_error=event.get("is_error"))
    elif event["type"] in ("assistant", "user"):
        for block in event["message"].get("content", []):
            if isinstance(block, dict):
                yield block


class Tracker:
    def __init__(self, projected=None, scopes=()):
        self.projected = set(projected) if projected is not None else None
        self.new_paths = {path for path in scopes if self.projected is not None
                          and path not in self.projected
                          and not any(p.startswith(path + "/") for p in self.projected)}
        self.calls = {}
        self.reads = set()
        self.edits = set()
        self.edit_messages = set()
        self.counts = Counter()
        self.edit_attempts = 0
        self.failed_edits = 0
        self.read_errors = 0

    def observe(self, event):
        for block in blocks(event):
            if block.get("type") == "tool_result":
                self.result(block)
                continue
            tool = block.get("name")
            if block.get("type") != "tool_use" or tool not in ("Read", "Edit", "Write"):
                continue
            if event["type"] == "user":
                continue
            args = block.get("input") or {}
            if isinstance(args, str):
                args = json.loads(args)
            path = normpath(args.get("file_path") or "").removeprefix("/work/")
            if tool == "Read":
                key = path, str(args.get("offset")), str(args.get("limit"))
                if key in self.reads:
                    self.counts["repeated_reads"] += 1
                self.reads.add(key)
            else:
                self.edit_attempts += 1
                message = message_id(event)
                if message:
                    self.edit_messages.add(message)
                self.reads.clear()
                # A request repeated byte for byte is different from several edits
                # to separate locations in the same file.
                key = hash(json.dumps(args, sort_keys=True))
                if key in self.edits:
                    self.counts["repeated_edits"] += 1
                self.edits.add(key)
            if block.get("id") is not None:
                self.calls[block["id"]] = tool, path

    def result(self, block):
        entry = self.calls.pop(block.get("tool_use_id"), None)
        if not entry:
            return
        tool, path = entry
        error = bool(block.get("is_error"))
        if tool == "Read":
            if error:
                if path in self.new_paths:
                    self.new_paths.remove(path)
                    message = str(block.get("content") or "").lower()
                    if any(text in message for text in
                           ("file does not exist", "no such file or directory", "enoent")):
                        self.counts["new_file_probes"] += 1
                        return
                self.read_errors += 1
                if self.projected is not None and path not in self.projected:
                    self.counts["unprojected_read_errors"] += 1
                else:
                    self.counts["other_read_errors"] += 1
            return
        if error:
            self.failed_edits += 1
            self.counts["edit_errors"] += 1
        else:
            self.failed_edits = 0
            self.counts["completed_edits"] += 1
            self.new_paths.discard(path)
            if self.projected is not None:
                self.projected.add(path)

    def signals(self):
        return {name: self.counts[name] for name in
                ("repeated_reads", "repeated_edits", "edit_errors", "unprojected_read_errors")
                if self.counts[name] >= 3}

    def stalled(self, turns):
        if self.failed_edits >= 3 and not self.calls:
            return "repeated_edit_failures"
        if self.edit_attempts:
            return None
        if turns >= 8:
            return "no_edit_after_eight_requests"
        if turns >= 4 and (self.read_errors >= 3 or self.counts["repeated_reads"] >= 3):
            return "unproductive_reads"
        return None
