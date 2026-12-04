"""A folder catalogue in memory, with no files, header codec or persistence."""

import os
from contextlib import contextmanager
from dataclasses import replace
from threading import RLock

from gyldan_core import (
    DatabaseCatalog,
    DatabaseInfo,
    DatabaseProblem,
    DatabaseRefused,
    NotAcceptable,
    NotAllowed,
    NotThere,
    WriterBusy,
    select_database,
    validate_database_name,
)
from gyldan_core.migrations import reject_migration_reentry
from gyldan_core.values import _text, _uuid

from .state import _Session
from .storage import MemoryStorage


class MemoryCatalog(DatabaseCatalog):
    def __init__(self, *, ids=None):
        self._ids = ids
        self._entries = {}
        self._lock = RLock()
        self._pid = os.getpid()

    def _check(self):
        if self._pid != os.getpid():
            raise NotAllowed("forked")

    @staticmethod
    def _session(owner, read_only=False):
        result = MemoryStorage.__new__(MemoryStorage)
        result._session = _Session(owner, read_only=read_only)
        return result

    def create(self, name, *, database_id=None):
        reject_migration_reentry()
        self._check()
        validate_database_name(name)
        if database_id is not None:
            _uuid(database_id)
        with self._lock:
            if any(info.name == name for info, _ in self._entries.values()):
                raise DatabaseRefused("already_exists")
            storage = MemoryStorage(ids=self._ids, database_id=database_id)
            identity = storage.database_id()
            if identity in self._entries:
                storage.close()
                raise DatabaseRefused("duplicate_database_id")
            # Match gyldan-catalog's published DatabaseStem/name_of grammar.
            info = DatabaseInfo(name, name + ".jrnl", identity)
            candidate = dict(self._entries)
            candidate[identity] = (info, storage._session.owner)
            self._entries = candidate
            return storage

    def databases(self):
        self._check()
        with self._lock:
            return [
                info
                for info, _ in sorted(
                    self._entries.values(), key=lambda pair: pair[0].name
                )
            ]

    def open(self, database_id=None, *, name=None, root_journal=None, read_only=False):
        self._check()
        if type(read_only) is not bool:
            raise NotAcceptable("invalid_open_options")
        with self._lock:
            # Always inspect the entire inventory, including explicit selection.
            info = select_database(
                self.databases(), database_id, name=name, root_journal=root_journal
            )
            return self._session(self._entries[info.database_id][1], read_only)

    def refuse(self, database_id, reason):
        """Test setup: refuse later opens while preserving inventory diagnostics."""
        reject_migration_reentry()
        self._check()
        _uuid(database_id)
        _text(reason, nonempty=True)
        with self._lock:
            if database_id not in self._entries:
                raise NotThere("database")
            info, owner = self._entries[database_id]
            problem = DatabaseProblem(reason, names=(info.root_journal,))
            candidate = dict(self._entries)
            candidate[database_id] = replace(info, problems=(problem,)), owner
            self._entries = candidate

    @contextmanager
    def hold_writer(self, database_id, handle_id):
        """Test setup: reserve one named/UUID unit, never the whole database."""
        reject_migration_reentry()
        self._check()
        _uuid(database_id)
        _text(handle_id, nonempty=True)
        with self._lock:
            if database_id not in self._entries:
                raise NotThere("database")
            owner = self._entries[database_id][1]
            with owner.lock:
                matches = tuple(
                    unit
                    for unit in owner.units.values()
                    if unit.identity == handle_id or unit.label == handle_id
                )
            if len(matches) != 1:
                raise NotThere("handle")
            unit = matches[0]
            if not unit.writer.acquire(blocking=False):
                raise WriterBusy("writer_busy", unit.identity)
        try:
            yield
        finally:
            if self._pid == os.getpid():
                unit.writer.release()
