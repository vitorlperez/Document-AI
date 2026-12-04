"""Conversation memory: stored turns as the person may see them now, and what they leave behind.

`ConversationService` is the persistence boundary (ownership rechecked on every access, answers
tombstoned when their sources are no longer authorized). `ConversationState` is what earlier turns
leave for the current message to refer to; the helpers below read it out of stored messages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.scoping import OrganizationScope
from app.knowledge.derived_visibility import HIDDEN_NOTICE, hidden_response, message_visibility
from app.knowledge.models import Conversation, ConversationMessage, Document
from app.knowledge.space_seals import spaces_by_document, spaces_payload
from app.library.models import LibraryNode
from app.library.service import LibraryService, SyncAccessDenied
from app.spaces.access import SpaceAccessResolver
from app.workspaces.models import WorkspaceFolder

MAX_HISTORY_MESSAGES = 12
MAX_PLANNER_HISTORY_MESSAGES = 4


class ConversationService:
    """Persistence boundary that rechecks ownership on every access."""

    def __init__(self, session: Session):
        self.session = session

    def history(
        self, *, scope: OrganizationScope, user_id: UUID, conversation_id: UUID
    ) -> tuple[Conversation, list[ConversationMessage]]:
        LibraryService(self.session).require_member(scope=scope, user_id=user_id)
        conversation = self.session.scalar(
            select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.organization_id == scope.organization_id,
                Conversation.user_id == user_id,
            )
        )
        if conversation is None:
            raise SyncAccessDenied("conversation unavailable")
        messages = list(
            self.session.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id == conversation.id)
                .order_by(ConversationMessage.position.desc())
                .limit(MAX_HISTORY_MESSAGES)
            )
        )
        return conversation, self._present(scope, user_id, list(reversed(messages)))

    def _present(
        self, scope: OrganizationScope, user_id: UUID, messages: list[ConversationMessage]
    ) -> list[ConversationMessage]:
        """Stored answers as the person may see them NOW (ADR-0021 §8.2): an answer that cites anything outside
        their current access is replaced by a tombstone, and surviving citations get today's Space seals.

        Messages are detached before they change, so nothing here can be flushed back to the database."""
        assistants = [message for message in messages if message.role == "assistant"]
        if not assistants:
            return messages
        access = SpaceAccessResolver(self.session).resolve(scope=scope, user_id=user_id)
        visible = message_visibility(self.session, access, assistants)
        cited = [UUID(str(item["document_id"])) for message in assistants if visible[message.id]
                 for item in _stored_citations(message)]
        seals = spaces_by_document(self.session, access, cited)
        for message in assistants:
            if message in self.session:
                self.session.expunge(message)
            if not visible[message.id]:
                message.content, message.context, message.response = HIDDEN_NOTICE, None, hidden_response()
                continue
            citations = _stored_citations(message)
            if citations:
                message.response = {**message.response, "citations": [
                    {**item, "spaces": spaces_payload(seals.get(UUID(str(item["document_id"])), ()))}
                    for item in citations]}
        return messages

    def create_or_load(
        self, *, scope: OrganizationScope, user_id: UUID, conversation_id: UUID | None, question: str
    ) -> tuple[Conversation, list[ConversationMessage]]:
        LibraryService(self.session).require_member(scope=scope, user_id=user_id)
        if conversation_id is not None:
            return self.history(scope=scope, user_id=user_id, conversation_id=conversation_id)
        conversation = Conversation(
            organization_id=scope.organization_id, user_id=user_id, title=question[:160]
        )
        self.session.add(conversation)
        self.session.flush()
        return conversation, []

    def append(
        self,
        *,
        conversation: Conversation,
        role: str,
        content: str,
        context: dict[str, object] | None = None,
        response: dict[str, object] | None = None,
    ) -> ConversationMessage:
        locked_conversation = self.session.scalar(
            select(Conversation)
            .where(Conversation.id == conversation.id)
            .with_for_update()
        )
        if locked_conversation is None:
            raise SyncAccessDenied("conversation unavailable")
        position = int(
            self.session.scalar(
                select(func.coalesce(func.max(ConversationMessage.position), 0)).where(
                    ConversationMessage.conversation_id == locked_conversation.id
                )
            )
            or 0
        ) + 1
        message = ConversationMessage(
            conversation_id=locked_conversation.id, position=position, role=role, content=content,
            context=context, response=response,
        )
        self.session.add(message)
        self.session.flush()
        return message


@dataclass(frozen=True)
class ConversationState:
    """What earlier turns left behind that the current message may refer to."""

    listed_files: list[tuple[UUID, UUID | None, str]]
    previous_turn_mentions: list[tuple[str, UUID]]
    previous_answer: str | None
    # Last messages as the classifier sees them, including the end of cited answers.
    recent_messages: list[dict[str, object]] = field(default_factory=list)
    # The previous answer cited a document that is no longer authorized: it is kept out of everything
    # the AI sees and the request is rebuilt from current sources.
    memory_excluded: bool = False
    # The answer that carries the file listing was excluded: its names are not sent to the classifier.
    # `listed_files` stay as targets only, so the current authorization (and its denials) still decides.
    listing_excluded: bool = False
    listing_truncated: bool = False
    empty_selection: bool = False
    direct_folder_inventory: bool = False

    @classmethod
    def from_history(
        cls, history: list[ConversationMessage], *, excluded: frozenset[int] = frozenset(),
    ) -> ConversationState:
        """`excluded` holds the indexes of assistant answers whose provenance is no longer authorized."""
        latest = _latest_answer_index(history)
        window_start = max(len(history) - MAX_PLANNER_HISTORY_MESSAGES, 0)
        listed_files, listing = _previous_listed_files(history)
        listing_context = (history[listing].context or {}).get("resolved_context") if listing is not None else None
        return cls(
            listed_files=listed_files,
            previous_turn_mentions=_previous_turn_mentions(history),
            previous_answer=None if latest is None or latest in excluded else history[latest].content,
            recent_messages=_planner_history([
                message for index, message in enumerate(history[window_start:], window_start)
                if index not in excluded
            ]),
            memory_excluded=latest in excluded,
            listing_excluded=listing in excluded,
            listing_truncated=bool(
                isinstance(listing_context, dict) and listing_context.get("inventory_truncated")
            ),
            empty_selection=listing is not None and not listed_files,
            direct_folder_inventory=bool(
                isinstance(listing_context, dict)
                and listing_context.get("inventory_scope") == "direct_folder_files"
            ),
        )

    def files(self) -> list[UUID]:
        """Files the conversation is about: the previous turn's attached files, else the last listed ones."""
        attached = [node_id for kind, node_id in self.previous_turn_mentions if kind == "file"]
        return attached or [node_id for node_id, _folder, _name in self.listed_files]


def _stored_citations(message: ConversationMessage) -> list[dict]:
    """Citations of a stored answer that name a well-formed document id."""
    items = (message.response or {}).get("citations")
    found = []
    for item in items if isinstance(items, list) else []:
        try:
            UUID(str((item or {}).get("document_id")))
        except (AttributeError, ValueError):
            continue
        found.append(item)
    return found


def _answer_provenance(message: ConversationMessage) -> tuple[set[UUID], set[UUID]]:
    """Documents cited and file nodes listed by one stored answer."""
    documents: set[UUID] = set()
    nodes: set[UUID] = set()
    citations = (message.response or {}).get("citations")
    for item in citations if isinstance(citations, list) else []:
        try:
            documents.add(UUID(str(item.get("document_id"))))
        except (AttributeError, ValueError):
            continue
    references = (message.context or {}).get("references")
    for item in references if isinstance(references, list) else []:
        if isinstance(item, dict) and item.get("kind") == "file":
            try:
                nodes.add(UUID(str(item.get("id"))))
            except ValueError:
                continue
    return documents, nodes


def _previous_turn_mentions(history: list[ConversationMessage]) -> list[tuple[str, UUID]]:
    """Files and folders attached to the most recent earlier user message that had any."""
    for message in reversed(history):
        if message.role != "user":
            continue
        raw = (message.context or {}).get("mentions")
        if not isinstance(raw, list):
            continue
        resolved: list[tuple[str, UUID]] = []
        for item in raw:
            if not isinstance(item, dict) or item.get("kind") not in {"file", "folder"}:
                continue
            try:
                resolved.append((str(item["kind"]), UUID(str(item.get("node_id")))))
            except ValueError:
                continue
        if resolved:
            return resolved
    return []


def _latest_answer_index(history: list[ConversationMessage]) -> int | None:
    """Index of the latest assistant answer with content: the previous answer of the conversation."""
    return next(
        (index for index in range(len(history) - 1, -1, -1)
         if history[index].role == "assistant" and history[index].content.strip()),
        None,
    )


def _previous_listed_files(
    history: list[ConversationMessage],
) -> tuple[list[tuple[UUID, UUID | None, str]], int | None]:
    """Files of the latest answer that listed any, in the order the user saw them, and its index."""
    for position in range(len(history) - 1, -1, -1):
        message = history[position]
        references = (message.context or {}).get("references")
        if not isinstance(references, list):
            continue
        files: list[tuple[UUID, UUID | None, str]] = []
        for item in references:
            if not isinstance(item, dict) or item.get("kind") != "file" or not isinstance(item.get("id"), str):
                continue
            try:
                folder = item.get("folder_id")
                files.append((
                    UUID(item["id"]), UUID(folder) if isinstance(folder, str) else None, str(item.get("name", "")),
                ))
            except ValueError:
                continue
        if files:
            return files, position
        resolved = (message.context or {}).get("resolved_context")
        if isinstance(resolved, dict) and resolved.get("intent") in {
            "list_files", "list_files_with_summaries", "inventory_stats", "select_files_by_topic",
        }:
            return [], position
    return [], None


def _previous_cited_files(
    session: Session, history: list[ConversationMessage], organization_id: UUID,
) -> list[tuple[UUID, UUID | None, str]]:
    """Recover catalog targets from the latest answer's cited documents.

    Search answers have citations but no inventory references. Match document
    provenance to the local catalog; access is checked again when tools run.
    """
    for message in reversed(history):
        if message.role != "assistant":
            continue
        citations = (message.response or {}).get("citations")
        if not isinstance(citations, list):
            return []
        ids: list[UUID] = []
        for item in citations:
            if not isinstance(item, dict):
                continue
            try:
                ids.append(UUID(str(item.get("document_id"))))
            except ValueError:
                continue
        if not ids:
            return []
        rows = session.execute(
            select(Document.id, LibraryNode.id, LibraryNode.name)
            .join(WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id)
            .join(
                LibraryNode,
                (LibraryNode.source_id == WorkspaceFolder.source_id)
                & (LibraryNode.external_id == Document.external_file_id),
            )
            .where(
                Document.id.in_(ids), Document.organization_id == organization_id,
                WorkspaceFolder.organization_id == organization_id,
                LibraryNode.organization_id == organization_id, LibraryNode.kind == "file",
            )
        )
        by_document = {document_id: (node_id, None, name) for document_id, node_id, name in rows}
        return list(dict.fromkeys(by_document[document_id] for document_id in ids if document_id in by_document))
    return []


def _planner_history(history: list[ConversationMessage]) -> list[dict[str, object]]:
    return [
        {"role": item.role, "content": item.content}
        for item in history[-MAX_PLANNER_HISTORY_MESSAGES:]
    ]
