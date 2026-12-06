"""Coordinated smart-dedup staging and rollback for a trusted disk backend.

No default disk backend is provided. This code never purges backups, changes
ownership, recycles files or runs on startup. All methods require the app's
separate user confirmation before writing to source paths.
"""
from dataclasses import dataclass
from typing import ContextManager, Protocol

from .archive_journal import Intent, Journal, Source, rollback_choice
from .disk import _check


@dataclass(frozen=True)
class Evidence:
    same_volume: bool
    same_folder: bool
    original: str
    backup_verified: bool


class Backend(Protocol):
    def lock(self, intent: Intent) -> ContextManager: ...
    def verify_archive(self, intent: Intent) -> None: ...
    def verify_prepared(self, intent: Intent, source: Source) -> None: ...
    def publish_link(self, intent: Intent, source: Source) -> None: ...
    def verify_link(self, intent: Intent, source: Source) -> None: ...
    def evidence(self, intent: Intent, source: Source) -> Evidence: ...
    def rollback(self, intent: Intent, source: Source, expected: Evidence) -> None: ...
    # Implementations must lock across processes/reopen for the same sources,
    # and revalidate current volume, parent, file and link identities within
    # each actual write. Use guarded non-overwriting primitives, not a
    # path-exists test followed by an unconditional replacement.
    #
    # verify_prepared confirms original hash/identity/permissions and verifies
    # staged link at its own path, leaving original names alone.
    # publish_link preserves the actual original as a sibling backup before
    # publishing the preverified link. An intervening error leaves the intent
    # and backup available. verify_link reads content via the original path.
    # rollback verifies backup and expected original/link immediately before
    # restoring, preserving any unrecognized occupant.


def stage(intent: Intent, journal: Journal, disk: Backend, *, confirmed=False, cancel=None):
    """Make original links usable, but do not reclaim space until a later review."""
    if confirmed is not True:
        raise ValueError("请先确认本批次涉及的文件和变化。")
    intent.validate()
    with disk.lock(intent):
        _check(cancel)
        disk.verify_archive(intent)
        for source in intent.sources:
            _check(cancel)
            disk.verify_prepared(intent, source)
        _check(cancel)
        journal.begin(intent)
        for source in intent.sources:
            _check(cancel)
            disk.verify_archive(intent)
            disk.publish_link(intent, source)
            disk.verify_link(intent, source)
        _check(cancel)
        disk.verify_archive(intent)
        for source in intent.sources:
            _check(cancel)
            disk.verify_link(intent, source)
        journal.mark(intent.transaction, current="prepared", following="verified")


def restore_originals(transaction, journal: Journal, disk: Backend, *, confirmed=False, cancel=None):
    """Undo only unfinished staging, including after restarting with the vault offline."""
    if confirmed is not True:
        raise ValueError("请先确认恢复这批文件。")
    intent, _ = journal.get(transaction)
    with disk.lock(intent):
        current, phase = journal.get(transaction)
        if current != intent or phase not in ("prepared", "verified"):
            raise ValueError("这批记录已变化或不再处于可回退状态。")
        results = []
        for source in intent.sources:
            _check(cancel)
            proof = disk.evidence(intent, source)
            action = rollback_choice(phase, source_volume_matches=proof.same_volume,
                                     parent_matches=proof.same_folder, original=proof.original,
                                     backup_verified=proof.backup_verified)
            if action in ("restore_without_overwrite", "restore_over_managed_link"):
                disk.rollback(intent, source, proof)
                after = disk.evidence(intent, source)
                if not (after.same_volume and after.same_folder and after.original == "intact"):
                    raise ValueError("暂时无法核对已恢复的原文件；操作记录保留。")
                action = "restored"
            results.append((source, action))
        if all(action in ("restored", "already_independent") for _, action in results):
            journal.mark(transaction, current=phase, following="rolled_back")
        return tuple(results)
