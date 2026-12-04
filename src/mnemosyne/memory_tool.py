"""Claude memory tool (memory_20250818) commands over owner-scoped documents.

Each file under /memories is one private document whose id is the path
without its leading slash. Directories are implicit path prefixes. Writes are
assistant-authored (trust tier 2); delete retires the text from active recall
and keeps its history, it erases nothing.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import uuid4

from mnemosyne.answering import AnswerReadContext
from mnemosyne.document_storage import DocumentConflict, opaque_id
from mnemosyne.documents import DocumentService

ROOT = "/memories"
_ASSISTANT_TIER = 2


class MemoryToolError(ValueError):
    """A command failed; the message is the text the agent should see."""


def _size(n: int) -> str:
    return str(n) if n < 1024 else f"{n / 1024:.1f}K"


def _numbered(text: str, start: int = 1) -> str:
    return "\n".join(f"{i:6d}\t{line}" for i, line in enumerate(text.split("\n"), start))


class MemoryToolAdapter:
    """Run view, create, str_replace, insert, delete and rename for one caller."""

    def __init__(self, service: DocumentService, context: AnswerReadContext):
        self.service = service
        self.read_context = context
        self.write_context = replace(context, source_trust_tier=max(context.source_trust_tier or 0, _ASSISTANT_TIER))

    def execute(self, args: dict[str, Any]) -> str:
        command = args.get("command")
        if command not in {"view", "create", "str_replace", "insert", "delete", "rename"}:
            raise MemoryToolError(f"Error: Unknown command {command!r}")
        try:
            return getattr(self, command)(**{k: v for k, v in args.items() if k != "command"})
        except DocumentConflict as error:
            raise MemoryToolError(f"Error: The file changed while editing ({error}); view it again and retry") from error
        except (PermissionError, TypeError) as error:
            raise MemoryToolError(f"Error: {error}") from error

    @staticmethod
    def _id(path: Any) -> str:
        if type(path) is not str:
            raise MemoryToolError("Error: path must be a string")
        clean = path.rstrip("/") or "/"
        if clean != ROOT and not clean.startswith(ROOT + "/"):
            raise MemoryToolError(f"Error: The path {path} must be inside {ROOT}")
        document_id = clean.lstrip("/")
        if any(part in {"", ".", ".."} for part in document_id.split("/")):
            raise MemoryToolError(f"Error: The path {path} is not a valid memory path")
        try:
            return opaque_id(document_id, "path")
        except ValueError as error:
            raise MemoryToolError(f"Error: The path {path} is not a valid memory path") from error

    def _get(self, path: str):
        view = self.service.get(self.read_context, self._id(path))
        if view is None:
            raise MemoryToolError(f"Error: The path {path} does not exist. Please provide a valid path.")
        return view

    def _write(self, document_id: str, text: str, expected_revision: int | None) -> None:
        op = f"op-{uuid4().hex}"
        if expected_revision is None:
            self.service.create(self.write_context, document_id, text, operation_id=op, actor="assistant")
        else:
            self.service.replace(self.write_context, document_id, text, operation_id=op,
                                 expected_revision=expected_revision, actor="assistant")

    def _transaction(self) -> Any:
        return self.service.engine.source_transaction(self.write_context.tenant_id, self.write_context.branch)

    def _files(self, document_id: str) -> list[tuple[str, int, int]]:
        return self.service.list(self.read_context, document_id + "/")

    def view(self, path: str, view_range: list[int] | None = None) -> str:
        document_id = self._id(path)
        view = self.service.get(self.read_context, document_id)
        if view is None:
            files = self._files(document_id)
            if not files and document_id != ROOT.lstrip("/"):
                raise MemoryToolError(f"Error: The path {path} does not exist. Please provide a valid path.")
            lines = [f"{_size(sum(size for _, _, size in files))}\t/{document_id}"]
            lines += [f"{_size(size)}\t/{name}" for name, _, size in files]
            return (f"Here're the files and directories up to 2 levels deep in /{document_id}, "
                    "excluding hidden items and node_modules:\n" + "\n".join(lines))
        lines = view.content.split("\n")
        start, end = 1, len(lines)
        if view_range is not None:
            if (type(view_range) is not list or len(view_range) != 2
                    or not all(type(n) is int for n in view_range)
                    or not 1 <= view_range[0] <= len(lines) or not (view_range[1] == -1 or view_range[0] <= view_range[1])):
                raise MemoryToolError(f"Error: Invalid view_range {view_range}; lines run from 1 to {len(lines)}")
            start, end = view_range[0], len(lines) if view_range[1] == -1 else min(view_range[1], len(lines))
        return f"Here's the content of {path} with line numbers:\n" + _numbered("\n".join(lines[start - 1:end]), start)

    def create(self, path: str, file_text: str) -> str:
        document_id = self._id(path)
        if document_id == ROOT.lstrip("/") or self.service.get(self.read_context, document_id) is not None:
            raise MemoryToolError(f"Error: File {path} already exists")
        self._write(document_id, file_text, None)
        return f"File created successfully at: {path}"

    def str_replace(self, path: str, old_str: str, new_str: str = "") -> str:
        view = self._get(path)
        count = view.content.count(old_str) if old_str else 0
        if count == 0:
            raise MemoryToolError(f"No replacement was performed, old_str `{old_str}` did not appear verbatim in {path}.")
        if count > 1:
            numbers = [i for i, line in enumerate(view.content.split("\n"), 1) if old_str in line]
            raise MemoryToolError(f"No replacement was performed. Multiple occurrences of old_str `{old_str}` "
                                  f"in lines: {numbers}. Please ensure it is unique")
        text = view.content.replace(old_str, new_str, 1)
        self._write(view.document_id, text, view.revision)
        return "The memory file has been edited.\n" + _numbered(text)

    def insert(self, path: str, insert_line: int, insert_text: str) -> str:
        view = self._get(path)
        lines = view.content.split("\n")
        if type(insert_line) is not int or not 0 <= insert_line <= len(lines):
            raise MemoryToolError(f"Error: Invalid `insert_line` parameter: {insert_line}. "
                                  f"It should be within the range of lines of the file: [0, {len(lines)}]")
        lines[insert_line:insert_line] = insert_text.split("\n")
        self._write(view.document_id, "\n".join(lines), view.revision)
        return f"The file {path} has been edited."

    def delete(self, path: str) -> str:
        document_id = self._id(path)
        if document_id == ROOT.lstrip("/"):
            raise MemoryToolError(f"Error: Cannot delete the {ROOT} directory itself")
        view = self.service.get(self.read_context, document_id)
        targets = [(document_id, view.revision)] if view is not None else [
            (name, revision) for name, revision, _ in self._files(document_id)]
        if not targets:
            raise MemoryToolError(f"Error: The path {path} does not exist")
        with self._transaction():  # a directory is deleted whole or not at all
            for name, revision in targets:
                self.service.delete(self.write_context, name, operation_id=f"op-{uuid4().hex}",
                                    expected_revision=revision)
        return f"Successfully deleted {path}"

    def rename(self, old_path: str, new_path: str) -> str:
        view = self._get(old_path)
        new_id = self._id(new_path)
        if self.service.get(self.read_context, new_id) is not None or self._files(new_id):
            raise MemoryToolError(f"Error: The destination {new_path} already exists")
        with self._transaction():  # a refused delete of the old path must not leave the new copy
            self._write(new_id, view.content, None)
            self.service.delete(self.write_context, view.document_id, operation_id=f"op-{uuid4().hex}",
                                expected_revision=view.revision)
        return f"Successfully renamed {old_path} to {new_path}"


def anthropic_memory_tool(adapter: MemoryToolAdapter) -> Any:
    """A BetaAbstractMemoryTool for the anthropic SDK's tool runner (SDK imported lazily)."""
    from anthropic.lib.tools import BetaAbstractMemoryTool

    def run(_self: Any, command: Any) -> str:
        try:
            return adapter.execute(command.model_dump(exclude_none=True))
        except MemoryToolError as error:
            return str(error)

    methods = {name: run for name in ("view", "create", "str_replace", "insert", "delete", "rename")}
    return type("MnemosyneMemoryTool", (BetaAbstractMemoryTool,), methods)()
