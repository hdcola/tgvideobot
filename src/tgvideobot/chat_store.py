from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


class ChatStore:
    """Dynamically authorized chat ids persisted in a JSON file (atomic writes)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._ids: set[int] = set()
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._ids = {int(x) for x in data}
        except FileNotFoundError:
            self._ids = set()
        except (ValueError, TypeError, OSError) as e:
            log.warning("cannot read %s (%s); starting with empty set", self.path, e)
            self._ids = set()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(sorted(self._ids), f)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @property
    def ids(self) -> set[int]:
        return set(self._ids)

    def __contains__(self, chat_id: object) -> bool:
        return chat_id in self._ids

    def __len__(self) -> int:
        return len(self._ids)

    def add(self, chat_id: int) -> bool:
        """Returns True if newly added."""
        if chat_id in self._ids:
            return False
        self._ids.add(chat_id)
        self._save()
        return True

    def remove(self, chat_id: int) -> bool:
        if chat_id not in self._ids:
            return False
        self._ids.discard(chat_id)
        self._save()
        return True
