"""Versioning for ``store/``: every write is one git commit with a ``change_id``.

Commit messages carry git trailers, so plain ``git log`` stays readable::

    add_note: Kick-off ACME

    Captured the decisions from today's meeting.

    Change-Id: c-3f9a1b2c4d5e
    Minime-Author: agent
    Minime-Profile: claude

Edits the user makes by hand (in Finder or an editor) are committed first, as
``Minime-Author: user``, so an agent change never swallows them and each can be
reverted on its own. A revert is a new commit, so it can be reverted too.

git runs with the user's hooks disabled and signing off, and with a fixed
identity, so a global git setup can neither block nor leak into the store.
"""

from __future__ import annotations

import contextlib
import logging
import subprocess
import threading
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from minime.errors import ChangeNotFoundError, NoChangeError, RevertConflictError, StoreError
from minime.paths import DataLayout

logger = logging.getLogger(__name__)

CHANGE_ID_KEY = "Change-Id"
AUTHOR_KEY = "Minime-Author"
PROFILE_KEY = "Minime-Profile"
REVERTS_KEY = "Minime-Reverts"
_TRAILER_KEYS = (CHANGE_ID_KEY, AUTHOR_KEY, PROFILE_KEY, REVERTS_KEY)
_GIT_SAFETY = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "user.name=minime",
    "-c",
    "user.email=minime@localhost",
    "-c",
    "core.quotepath=false",
)
_GIT_TIMEOUT_S = 60
_RECORD = "\x1e"
_FIELD = "\x1f"
USER_EDIT_SUBJECT = "user: edits made outside minime"
MAX_HISTORY = 200


@dataclass(frozen=True, slots=True)
class Change:
    """One versioned change to the store.

    Attributes:
        change_id: Stable id to pass to ``revert``.
        author: ``agent`` or ``user``.
        profile: Client profile that made an agent change; empty for user edits.
        time: Commit time, ISO 8601.
        summary: What happened (the commit subject).
        reason: Why, as given by the agent.
        paths: Changed paths, relative to ``store/``.
        reverts: The ``change_id`` (or comma-separated ids) this change undid, if it is a revert.
    """

    change_id: str
    author: str
    profile: str
    time: str
    summary: str
    reason: str
    paths: tuple[str, ...] = field(default=())
    reverts: str = ""


def new_change_id() -> str:
    """Return a fresh change id.

    Returns:
        ``c-`` followed by 12 hex digits.
    """
    return f"c-{uuid.uuid4().hex[:12]}"


class GitStore:
    """The git repository in ``store/``; all methods are safe to call from several threads."""

    def __init__(self, layout: DataLayout) -> None:
        """Bind to a data folder whose store was created by ``minime init``.

        Args:
            layout: The data folder.

        Raises:
            StoreError: If ``store/`` is not a git repository.
        """
        if not (layout.store / ".git").exists():
            raise StoreError(f"{str(layout.store)!r} is not a git repository; run `minime init`.")
        self._layout = layout
        self._lock = threading.RLock()

    @contextlib.contextmanager
    def change(
        self, *, summary: str, reason: str, profile: str, author: str = "agent"
    ) -> Iterator[list[Change]]:
        """Group the writes made inside the block into one commit.

        Pending hand edits are committed first, as their own user change. The
        lock is held for the whole block, so concurrent changes never interleave.
        The yielded list receives the new ``Change`` when the block exits.

        Args:
            summary: Commit subject, e.g. ``"add_note: Kick-off"``.
            reason: Why the change is made; required for agent changes.
            profile: Client profile making the change.
            author: ``agent`` or ``user``.

        Yields:
            A list that holds the committed change after the block.

        Raises:
            StoreError: If ``reason`` is blank for an agent change.
            NoChangeError: If the block changed nothing.

        Any exception inside the block discards the block's writes.
        """
        if author == "agent" and not reason.strip():
            raise StoreError("Every change needs a reason; got an empty one.")
        with self._lock:
            self.commit_user_edits()
            result: list[Change] = []
            try:
                yield result
            except BaseException:
                self._discard_uncommitted()
                raise
            result.append(
                self._commit_all(summary=summary, reason=reason, profile=profile, author=author)
            )

    def commit_user_edits(self) -> Change | None:
        """Commit whatever changed in the store since the last commit, as a user change.

        Returns:
            The user change, or ``None`` if nothing was pending.
        """
        with self._lock:
            if not self._has_pending_changes():
                return None
            change = self._commit_all(
                summary=USER_EDIT_SUBJECT,
                reason="Changes found in the store that minime did not make.",
                profile="",
                author="user",
            )
            logger.info("Store user edits committed change_id=%s", change.change_id)
            return change

    def history(self, *, path: str | None = None, limit: int = 20) -> list[Change]:
        """List versioned changes, newest first.

        Args:
            path: Only changes touching this path (relative to ``store/``).
            limit: Maximum number of changes, at most ``MAX_HISTORY``.

        Returns:
            The changes; commits without a ``Change-Id`` (e.g. the initial one) are left out.
        """
        fmt = _FIELD.join(
            [
                "%H",
                "%aI",
                "%s",
                "%b",
                *[f"%(trailers:key={key},valueonly)" for key in _TRAILER_KEYS],
            ]
        )
        args = [
            "log",
            f"--max-count={max(1, min(limit, MAX_HISTORY))}",
            "--name-only",
            f"--format={_RECORD}{fmt}{_FIELD}",
        ]
        if path:
            args += ["--", path]
        with self._lock:
            output = self._git(*args)
        changes = [_parse_record(record) for record in output.split(_RECORD) if record.strip()]
        return [change for change in changes if change is not None]

    def revert(self, change_id: str, *, reason: str, profile: str) -> Change:
        """Undo one change with a new commit.

        Args:
            change_id: The change to undo.
            reason: Why it is undone.
            profile: Client profile asking for the revert.

        Returns:
            The new change.
        """
        return self.revert_many([change_id], reason=reason, profile=profile)

    def revert_many(self, change_ids: Sequence[str], *, reason: str, profile: str) -> Change:
        """Undo several changes (e.g. one routine run) with one new commit; all or nothing.

        The changes are undone newest first, so later edits come off before the
        ones they built on.

        Args:
            change_ids: The changes to undo, in any order.
            reason: Why they are undone.
            profile: Client profile asking for the revert.

        Returns:
            The new change.

        Raises:
            StoreError: If no change id is given.
            ChangeNotFoundError: If a change id is unknown; nothing is changed.
            RevertConflictError: If later changes touched the same lines; nothing is changed.
        """
        unique = list(dict.fromkeys(change_ids))
        if not unique:
            raise StoreError("Give at least one change_id to revert.")
        with self._lock:
            found = [(change_id, *self._find_commit(change_id)) for change_id in unique]
            order = self._commit_order()
            found.sort(key=lambda item: order[item[1]])
            self.commit_user_edits()
            try:
                self._git("revert", "--no-commit", *(sha for _, sha, _ in found))
            except StoreError as exc:
                with contextlib.suppress(StoreError):
                    self._git("revert", "--abort")
                with contextlib.suppress(StoreError):
                    self._discard_uncommitted()
                ids = ", ".join(unique)
                message = (
                    f"Cannot revert {ids}: later changes touched the same content. "
                    "Edit the file instead, or revert the later changes first."
                )
                raise RevertConflictError(message) from exc
            if len(found) == 1:
                summary = f"revert: {found[0][2]}"
            else:
                summary = f"revert {len(found)} changes: " + "; ".join(s for _, _, s in found)
            ids = ", ".join(change_id for change_id, _, _ in found)
            return self._commit_all(
                summary=summary,
                reason=reason or f"Revert {ids}.",
                profile=profile,
                author="agent",
                reverts=ids,
            )

    def _commit_order(self) -> dict[str, int]:
        """Return each commit's position, newest first.

        Returns:
            Commit sha to index (0 is the newest commit).
        """
        return {sha: idx for idx, sha in enumerate(self._git("rev-list", "HEAD").split())}

    def _find_commit(self, change_id: str) -> tuple[str, str]:
        """Return the commit sha and subject for a change id.

        Args:
            change_id: The change id.

        Returns:
            The full sha and the commit subject.

        Raises:
            ChangeNotFoundError: If no commit carries the id.
        """
        output = self._git(
            "log",
            "--fixed-strings",
            f"--grep={CHANGE_ID_KEY}: {change_id}",
            f"--format=%H{_FIELD}%s",
        )
        for line in output.splitlines():
            sha, _, subject = line.partition(_FIELD)
            if sha:
                return sha, subject
        raise ChangeNotFoundError(f"No change with id {change_id!r}; see history for valid ids.")

    def _commit_all(
        self, *, summary: str, reason: str, profile: str, author: str, reverts: str = ""
    ) -> Change:
        """Stage everything in the store and commit it with minime's trailers.

        Args:
            summary: Commit subject.
            reason: Commit body.
            profile: Client profile, or empty.
            author: ``agent`` or ``user``.
            reverts: Change id being reverted, or empty.

        Returns:
            The committed change.

        Raises:
            NoChangeError: If there is nothing to commit.
        """
        self._git("add", "--all")
        if not self._git("diff", "--cached", "--name-only").strip():
            raise NoChangeError("Nothing changed, so nothing was committed.")
        change_id = new_change_id()
        trailers = [f"{CHANGE_ID_KEY}: {change_id}", f"{AUTHOR_KEY}: {author}"]
        if profile:
            trailers.append(f"{PROFILE_KEY}: {profile}")
        if reverts:
            trailers.append(f"{REVERTS_KEY}: {reverts}")
        message = f"{_one_line(summary)}\n\n{reason.strip()}\n\n" + "\n".join(trailers) + "\n"
        self._git("commit", "--quiet", "--no-verify", "-F", "-", stdin=message)
        return self.history(limit=1)[0]

    def _discard_uncommitted(self) -> None:
        """Undo the writes of a failed change block.

        Safe because the block started from a clean tree (hand edits were
        committed first), so everything uncommitted belongs to the failed block.
        """
        self._git("reset", "--hard", "--quiet")
        self._git("clean", "-d", "--force", "--quiet")

    def _has_pending_changes(self) -> bool:
        """Return whether the work tree differs from the last commit.

        Returns:
            Whether anything is modified, added or deleted.
        """
        return bool(self._git("status", "--porcelain").strip())

    def _git(self, *args: str, stdin: str | None = None) -> str:
        """Run git in the store and return its output.

        Args:
            *args: git arguments.
            stdin: Text to feed on standard input.

        Returns:
            Standard output.

        Raises:
            StoreError: If git fails.
        """
        try:
            completed = subprocess.run(
                ["git", *_GIT_SAFETY, *args],
                cwd=self._layout.store,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise StoreError(f"git {args[0]} failed in the store: {exc}") from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            raise StoreError(f"git {args[0]} failed in the store: {detail}")
        return completed.stdout


def _parse_record(record: str) -> Change | None:
    """Parse one ``git log`` record produced by ``GitStore.history``.

    Args:
        record: Fields separated by the field marker; changed paths follow the last field.

    Returns:
        The change, or ``None`` for commits without a change id.
    """
    parts = record.split(_FIELD)
    _sha, time, subject, body, change_id, author, profile, reverts = (p.strip() for p in parts[:8])
    if not change_id:
        return None
    paths = (
        tuple(line.strip() for line in parts[8].splitlines() if line.strip())
        if len(parts) > 8
        else ()
    )
    return Change(
        change_id=change_id,
        author=author or "agent",
        profile=profile,
        time=time,
        summary=subject,
        reason=_strip_trailers(body),
        paths=paths,
        reverts=reverts,
    )


def _strip_trailers(body: str) -> str:
    """Remove minime's trailer lines from a commit body.

    Args:
        body: The commit body.

    Returns:
        The reason text.
    """
    lines = [
        line
        for line in body.splitlines()
        if not line.startswith(tuple(f"{k}:" for k in _TRAILER_KEYS))
    ]
    return "\n".join(lines).strip()


def _one_line(text: str) -> str:
    """Collapse text to one line for a commit subject.

    Args:
        text: Any text.

    Returns:
        The text on one line, at most 120 characters.
    """
    return " ".join(text.split())[:120]
