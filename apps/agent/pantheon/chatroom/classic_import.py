"""Bring a user's classic-sandbox chats into their Agent App.

Two halves, both on the user's Agent App brain node:

- ``stage()`` runs at boot from the brain entrypoint, in the background. It
  gathers the classic conversations into ``<home>/.classic-state/memory``:
  those the Hub reads from the classic sandbox's Modal volume
  (``GET <PANTHEON_STATE_URL>/classic-chats``) and those already on this
  node's own volume (a classic K8s sandbox used this very volume). A new
  stage replaces the old one whole, and only once it is complete.
- ``ClassicChats.import_new()`` runs in the Agent App when it lists chats.
  It copies every staged chat it has never handled into the default project's
  conversation store, and keeps a ledger of what it handled, so a chat the
  user deletes in the Agent App does not come back.

The classic stores are only ever read: they stay as they were, which is the
way back to the classic sandbox. An imported chat keeps its name, dates and
history and continues on the Agent App's default team (the classic team,
agent and model settings do not carry over).
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

#: The brain's volume. The Agent App process gets a minimal environment, so
#: the stage's location is fixed rather than passed.
BRAIN_HOME = Path("/workspace")
STAGE_NAME = ".classic-state"

#: Classic sandbox state roots, relative to its volume (both layouts).
STATE_ROOTS = (".pantheon", "default_workspace/.pantheon")
SUFFIXES = (".meta.json", ".jsonl")
CHAT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

#: Metadata an imported chat keeps. Team, agent, model and run state belong
#: to the classic sandbox and would not resolve in the Agent App.
KEPT_METADATA = ("last_activity_date", "name_generated",
                 "last_name_generation_message_count", "last_name_generation_time")

FETCH_TIMEOUT_SECS = 180


def _log(message: str) -> None:
    print(f"[classic-import] {message}", file=sys.stderr, flush=True)


def _chats_in(directory: Path) -> dict[str, Path]:
    """Complete conversations (metadata and transcript) in a store, id -> dir."""
    found = {}
    try:
        entries = list(directory.glob("*.meta.json"))
    except OSError:
        return found
    for meta in entries:
        chat_id = meta.name[:-len(".meta.json")]
        if CHAT_ID.match(chat_id) and (directory / f"{chat_id}.jsonl").is_file():
            found[chat_id] = directory
    return found


def _local_stores(home: Path) -> list[Path]:
    """The classic stores on this volume: both roots and registered projects."""
    stores = [home / root / "memory" for root in STATE_ROOTS]
    for root in STATE_ROOTS:
        try:
            registry = json.loads((home / root / "projects.json").read_text())
        except (OSError, ValueError):
            continue
        for project in registry.get("projects") or []:
            path = str(project.get("path") or "") if isinstance(project, dict) else ""
            match = re.match(r"^(?:/workspace|/__modal/volumes/[^/]+)/(.+)$", path.rstrip("/"))
            if match and ".." not in match.group(1).split("/"):
                stores.append(home / match.group(1) / ".pantheon" / "memory")
    return list(dict.fromkeys(stores))


def _fetch(url: str, token: str) -> bytes | None:
    """The Hub's tarball of the classic volume's chats; None when there are none."""
    request = urllib.request.Request(url.rstrip("/") + "/classic-chats", headers={"X-State-Token": token})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECS) as response:
        return response.read() if response.status == 200 else None


def _unpack(data: bytes, memory: Path) -> int:
    """Write the tarball's ``memory/<id><suffix>`` files; nothing else."""
    written = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            if not member.isfile() or not name.startswith("memory/") or "/" in name[len("memory/"):]:
                continue
            base = name[len("memory/"):]
            suffix = next((s for s in SUFFIXES if base.endswith(s)), None)
            if suffix is None or not CHAT_ID.match(base[:-len(suffix)]):
                continue
            target = memory / base
            if target.exists():
                continue  # this node's own copy wins
            source = tar.extractfile(member)
            if source is not None:
                target.write_bytes(source.read())
                written += 1
    return written


def stage(home: Path = BRAIN_HOME, url: str | None = None, token: str | None = None) -> bool:
    """Gather the classic chats into ``home/.classic-state``. True when staged."""
    home = Path(home)
    url = url if url is not None else os.environ.get("PANTHEON_STATE_URL", "").strip()
    token = token if token is not None else os.environ.get("PANTHEON_STATE_TOKEN", "").strip()
    work = home / f"{STAGE_NAME}.{os.getpid()}"
    shutil.rmtree(work, ignore_errors=True)
    memory = work / "memory"
    memory.mkdir(parents=True)
    try:
        chats = {}
        for store in _local_stores(home):
            for chat_id, directory in _chats_in(store).items():
                chats.setdefault(chat_id, directory)
        for chat_id, directory in chats.items():
            for suffix in SUFFIXES:
                source, target = directory / f"{chat_id}{suffix}", memory / f"{chat_id}{suffix}"
                try:
                    os.link(source, target)  # same volume: no copy
                except OSError:
                    shutil.copy2(source, target)
        if url and token:
            data = _fetch(url, token)
            if data:
                _unpack(data, memory)
        count = len(_chats_in(memory))
        (work / "manifest.json").write_text(json.dumps({
            "staged_at": datetime.now(timezone.utc).isoformat(), "chats": count}))
        current, retired = home / STAGE_NAME, home / f"{STAGE_NAME}.old.{os.getpid()}"
        if current.exists():
            current.rename(retired)
        work.rename(current)
        shutil.rmtree(retired, ignore_errors=True)
        _log(f"staged {count} classic chats")
        return True
    except (OSError, ValueError, tarfile.TarError, urllib.error.URLError) as e:
        # The previous stage, if any, stays: it was complete.
        _log(f"not staged this boot: {e}")
        shutil.rmtree(work, ignore_errors=True)
        return False


class ClassicChats:
    """The Agent App's side: import staged classic chats once each."""

    def __init__(self, stage_dir: Path, store_dir: Path, ledger: Path):
        self.stage_dir, self.store_dir, self.ledger = Path(stage_dir), Path(store_dir), Path(ledger)

    def _read_ledger(self) -> dict:
        try:
            value = json.loads(self.ledger.read_text())
            if isinstance(value, dict) and isinstance(value.get("chats"), list):
                return value
        except (OSError, ValueError):
            pass
        return {"staged_at": None, "chats": []}

    def _write(self, path: Path, data: bytes) -> None:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_bytes(data)
        os.replace(temporary, path)

    def _metadata(self, chat_id: str, raw: bytes) -> bytes:
        meta = json.loads(raw)
        extra = meta.get("extra_data") if isinstance(meta, dict) else None
        if not isinstance(extra, dict):
            raise ValueError("classic chat metadata is unreadable")
        kept = {key: extra[key] for key in KEPT_METADATA if key in extra}
        kept["project"] = {"workspace_mode": "project"}
        kept["classic_import"] = {"imported_at": datetime.now(timezone.utc).isoformat()}
        name = meta.get("name") if isinstance(meta.get("name"), str) else "Imported chat"
        return json.dumps({"id": chat_id, "name": name, "extra_data": kept}, ensure_ascii=False).encode()

    def import_new(self, skip=()) -> int:
        """Copy staged chats not yet handled; returns how many were imported.

        ``skip`` holds ids the Agent App is retiring. A chat already in the
        store (the same id) is recorded as handled and left alone.
        """
        try:
            manifest = json.loads((self.stage_dir / "manifest.json").read_text())
        except (OSError, ValueError):
            return 0
        ledger = self._read_ledger()
        if ledger.get("staged_at") == manifest.get("staged_at"):
            return 0
        handled = set(ledger["chats"])
        imported = 0
        self.store_dir.mkdir(parents=True, exist_ok=True)
        for chat_id in sorted(_chats_in(self.stage_dir / "memory")):
            if chat_id in handled or chat_id in skip:
                continue
            if (self.store_dir / f"{chat_id}.meta.json").exists():
                handled.add(chat_id)
                continue
            try:
                meta = self._metadata(chat_id, (self.stage_dir / "memory" / f"{chat_id}.meta.json").read_bytes())
                transcript = (self.stage_dir / "memory" / f"{chat_id}.jsonl").read_bytes()
            except (OSError, ValueError) as e:
                _log(f"chat {chat_id} not imported: {e}")
                continue
            # The transcript first: a listing shows a chat by its metadata.
            self._write(self.store_dir / f"{chat_id}.jsonl", transcript)
            self._write(self.store_dir / f"{chat_id}.meta.json", meta)
            handled.add(chat_id)
            imported += 1
        self._write(self.ledger, json.dumps({
            "staged_at": manifest.get("staged_at"), "chats": sorted(handled),
            "updated_at": time.time()}).encode())
        if imported:
            _log(f"imported {imported} classic chats")
        return imported


if __name__ == "__main__":
    if sys.argv[1:] != ["stage"]:
        sys.exit("usage: python -m pantheon.chatroom.classic_import stage")
    home = Path(os.environ.get("PANTHEON_STATE_HOME") or BRAIN_HOME)
    sys.exit(0 if stage(home) else 1)
