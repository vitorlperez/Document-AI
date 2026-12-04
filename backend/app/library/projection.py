"""Catalog projection: upserts provider metadata into the company Library tree.

Mixed into ``LibraryService``; every method works on ``self.session`` and the
service's ``filter_excluded_content``.
"""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.sqlids import ids_clause
from app.ingestion.service import DiscoveredDocument, SyncAccessDenied
from app.integrations.google_drive import RemoteFolder
from app.integrations.models import DataSource
from app.knowledge.models import Document
from app.library.models import LibraryNode
from app.library.tool_groups import LEGACY_SHARED_ROOT_NAME, provider_label
from app.workspaces.models import WorkspaceFolder, WorkspaceFolderSelection

SOURCE_ROOT_EXTERNAL_ID = "__company_library_source_root__"


class CatalogProjection:
    session: Session

    def project_successful_sync(
        self,
        *,
        organization_id: UUID,
        source: DataSource,
        documents: list[DiscoveredDocument],
        folders: list[RemoteFolder],
        workspace_folder_id: UUID | None = None,
        partial: bool = False,
        full_snapshot: bool = False,
        removed_file_ids: Collection[str] = (),
    ) -> None:
        """Upsert the synchronized provider metadata into the local catalog.

        This deliberately receives provider-neutral values. A new connector only
        needs to supply opaque IDs and parent relationships.

        A complete snapshot also prunes the catalog files of the source that it
        did not see and that no space indexes (orphans); an incremental run
        prunes only the orphans the source reported as gone.
        """
        if source.organization_id != organization_id:
            raise SyncAccessDenied("source tenant mismatch")
        documents, folders = self.filter_excluded_content(organization_id=organization_id,
            source_id=source.id, documents=documents, folders=folders,
            workspace_folder_id=workspace_folder_id)
        root = self._root(organization_id=organization_id, source=source)
        notion_candidates = (
            self._notion_projection_candidates(source_id=source.id,
                                              workspace_folder_id=workspace_folder_id)
            if source.provider == "notion" and workspace_folder_id is not None else set()
        )
        folder_by_id = {folder.id: folder for folder in folders}
        for remote_folder in folders:
            self._folder(
                organization_id=organization_id,
                source_id=source.id,
                root=root,
                external_id=remote_folder.id,
                folder_by_id=folder_by_id,
                visited=set(),
            )
        for document in documents:
            parent = self._folder_parent(
                organization_id=organization_id,
                source_id=source.id,
                root=root,
                parent_ids=document.parent_ids,
                folder_by_id=folder_by_id,
            )
            node = self._by_external(source_id=source.id, external_id=document.external_file_id)
            if node is None:
                node = LibraryNode(
                    organization_id=organization_id,
                    source_id=source.id,
                    parent_id=parent.id,
                    external_id=document.external_file_id,
                    kind="file",
                    name=document.name,
                    mime_type=document.mime_type,
                    source_url=document.source_url,
                )
                self.session.add(node)
            else:
                node.kind = "file"
                node.parent_id, node.name, node.mime_type, node.source_url = (
                    parent.id,
                    document.name,
                    document.mime_type,
                    document.source_url,
                )
        self.session.flush()
        if workspace_folder_id is None or partial:
            return
        if source.provider == "notion":
            self._remove_notion_legacy_folders(source=source, root=root)
            self._remove_empty_folders(source_id=source.id,
                                      preserved_external_ids={folder.id for folder in folders},
                                      candidate_ids=notion_candidates)
        if full_snapshot:
            seen = {document.external_file_id for document in documents}
            self.prune_orphan_file_nodes(
                organization_id=organization_id, source_id=source.id,
                keep_external_ids=seen, preserved_folder_external_ids={folder.id for folder in folders},
            )
        elif removed_file_ids:
            self.prune_orphan_file_nodes(
                organization_id=organization_id, source_id=source.id,
                only_external_ids=set(removed_file_ids),
                preserved_folder_external_ids={folder.id for folder in folders},
            )
        # A delta only carries what changed and the catalog is shared by every
        # space of the source: prune just the files this space saw disappear
        # at the source and that no other space still keeps.
        live = select(Document.external_file_id).join(
            WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id,
        ).where(
            WorkspaceFolder.source_id == source.id,
            Document.index_status != "removed",
        )
        gone = set(self.session.scalars(select(Document.external_file_id).where(
            Document.organization_id == organization_id,
            Document.workspace_folder_id == workspace_folder_id,
            Document.index_status == "removed",
            Document.external_file_id.not_in(live),
        )))
        if not gone:
            return
        stale = list(self.session.scalars(select(LibraryNode).where(
            LibraryNode.source_id == source.id,
            LibraryNode.kind == "file",
            ids_clause(self.session, LibraryNode.external_id, gone),
        )))
        self._delete_file_nodes(
            source_id=source.id, nodes=stale,
            preserved_external_ids={folder.id for folder in folders},
        )

    def orphan_file_ids(self, *, organization_id: UUID, source_id: UUID) -> set[str]:
        """External IDs of catalog files of the source that no space holds a live document for."""
        return {node.external_id for node in self._orphan_file_nodes(
            organization_id=organization_id, source_id=source_id)}

    def prune_orphan_file_nodes(
        self, *, organization_id: UUID, source_id: UUID,
        keep_external_ids: Collection[str] = (), only_external_ids: Collection[str] | None = None,
        preserved_folder_external_ids: Collection[str] = (),
    ) -> int:
        """Drop catalog files without a live document in any space, then the folders they emptied.

        ``keep_external_ids`` protects files a complete snapshot just saw (they are
        ingested by that same run); ``only_external_ids`` limits the sweep to files the
        source reported gone. Idempotent; files with any live document are never touched.
        """
        keep, only = set(keep_external_ids), None if only_external_ids is None else set(only_external_ids)
        stale = [node for node in self._orphan_file_nodes(organization_id=organization_id, source_id=source_id)
                 if node.external_id not in keep and (only is None or node.external_id in only)]
        if not stale:
            return 0
        self._delete_file_nodes(
            source_id=source_id, nodes=stale, preserved_external_ids=set(preserved_folder_external_ids),
        )
        return len(stale)

    def _delete_file_nodes(
        self, *, source_id: UUID, nodes: list[LibraryNode], preserved_external_ids: set[str],
    ) -> None:
        """Delete catalog file nodes, then the folders they emptied (up the ancestors)."""
        parents = {node.parent_id for node in nodes if node.parent_id is not None}
        for node in nodes:
            self.session.delete(node)
        self.session.flush()
        self._remove_empty_folders(
            source_id=source_id, preserved_external_ids=preserved_external_ids, candidate_ids=parents,
        )
        self.session.flush()

    def _orphan_file_nodes(self, *, organization_id: UUID, source_id: UUID) -> list[LibraryNode]:
        live = select(Document.external_file_id).join(
            WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id,
        ).where(
            WorkspaceFolder.source_id == source_id,
            Document.organization_id == organization_id,
            Document.index_status != "removed",
        )
        return list(self.session.scalars(select(LibraryNode).where(
            LibraryNode.organization_id == organization_id,
            LibraryNode.source_id == source_id,
            LibraryNode.kind == "file",
            LibraryNode.external_id.not_in(live),
        )))

    def _notion_projection_candidates(self, *, source_id: UUID,
                                     workspace_folder_id: UUID) -> set[UUID]:
        """Prune only the prior hierarchy of this space, including empty bases.

        Empty containers have no document provenance. Use their saved selections
        to distinguish this space's stale containers from another space's catalog.
        Capture before upserting, while old document parents are still available.
        """
        from app.integrations.notion import NOTION_CONTAINER_PREFIX, notion_item_id

        nodes = list(self.session.scalars(select(LibraryNode).where(
            LibraryNode.source_id == source_id)))
        by_id = {node.id: node for node in nodes}
        selections = list(self.session.scalars(select(WorkspaceFolderSelection).where(
            WorkspaceFolderSelection.workspace_folder_id == workspace_folder_id)))
        if any(selection.kind == "all_accessible" for selection in selections):
            return {node.id for node in nodes if node.kind == "folder"}
        roots = {notion_item_id(selection.external_folder_id) for selection in selections
                 if selection.kind == "folder"}
        roots.update(NOTION_CONTAINER_PREFIX + id for id in tuple(roots))
        scoped = {node.id for node in nodes if node.external_id in roots}
        while children := {node.id for node in nodes if node.parent_id in scoped} - scoped:
            scoped.update(children)
        document_ids = set(self.session.scalars(select(Document.external_file_id).where(
            Document.workspace_folder_id == workspace_folder_id)))
        pending = [node.id for node in nodes if node.external_id in document_ids or node.id in scoped]
        while pending:
            node = by_id[pending.pop()]
            if node.parent_id in by_id and node.parent_id not in scoped:
                scoped.add(node.parent_id)
                pending.append(node.parent_id)
        return {id for id in scoped if by_id[id].kind == "folder"}

    def _remove_notion_legacy_folders(self, *, source: DataSource, root: LibraryNode) -> None:
        """Discard old search placeholders once their document ID is repaired.

        Keep legacy folders backed by another unsynchronized space until its
        own content is rebuilt. Never delete a live file from that space.
        """
        from app.integrations.notion import NOTION_CONTAINER_PREFIX

        live = set(self.session.scalars(select(Document.external_file_id).join(
            WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id,
        ).where(WorkspaceFolder.source_id == source.id, Document.index_status != "removed")))
        legacy = list(self.session.scalars(select(LibraryNode).where(
            LibraryNode.source_id == source.id, LibraryNode.kind == "folder",
            ~LibraryNode.external_id.startswith(NOTION_CONTAINER_PREFIX),
        )))
        for node in legacy:
            if node.external_id in live:
                continue
            replacement = self._by_external(source_id=source.id,
                                            external_id=NOTION_CONTAINER_PREFIX + node.external_id)
            for child in self.session.scalars(select(LibraryNode).where(LibraryNode.parent_id == node.id)):
                child.parent_id = replacement.id if replacement else root.id
            self.session.flush()
            self.session.delete(node)
        self.session.flush()

    def _root(self, *, organization_id: UUID, source: DataSource) -> LibraryNode:
        root = self._by_external(source_id=source.id, external_id=SOURCE_ROOT_EXTERNAL_ID)
        provider_name = provider_label(source.provider)
        if root is None:
            root = LibraryNode(
                organization_id=organization_id,
                source_id=source.id,
                parent_id=None,
                external_id=SOURCE_ROOT_EXTERNAL_ID,
                kind="source",
                name=provider_name,
                mime_type=None,
                source_url=None,
            )
            self.session.add(root)
            self.session.flush()
        elif root.name == LEGACY_SHARED_ROOT_NAME:
            root.name = provider_name  # ferramenta única: nome antigo da raiz da conexão por pasta compartilhada
        return root

    def _folder_parent(
        self,
        *,
        organization_id: UUID,
        source_id: UUID,
        root: LibraryNode,
        parent_ids: tuple[str, ...],
        folder_by_id: dict[str, RemoteFolder],
    ) -> LibraryNode:
        parent_external_id = next((item for item in parent_ids if item != "root"), None)
        if parent_external_id is None:
            return root
        return self._folder(
            organization_id=organization_id,
            source_id=source_id,
            root=root,
            external_id=parent_external_id,
            folder_by_id=folder_by_id,
            visited=set(),
        )

    def _folder(
        self,
        *,
        organization_id: UUID,
        source_id: UUID,
        root: LibraryNode,
        external_id: str,
        folder_by_id: dict[str, RemoteFolder],
        visited: set[str],
    ) -> LibraryNode:
        existing = self._by_external(source_id=source_id, external_id=external_id)
        if external_id in visited:
            return existing or root
        visited.add(external_id)
        remote = folder_by_id.get(external_id)
        if remote is None:
            return existing or root
        parent_external_id = next((item for item in remote.parent_ids if item != "root" and item not in visited), None)
        parent = (
            self._folder(
                organization_id=organization_id,
                source_id=source_id,
                root=root,
                external_id=parent_external_id,
                folder_by_id=folder_by_id,
                visited=visited,
            )
            if parent_external_id is not None
            else root
        )
        if existing is not None:
            existing.parent_id = parent.id
            existing.name = remote.name
            if remote.kind in {"page", "database", "data_source"}:
                existing.mime_type = f"application/x-notion-{remote.kind}"
            return existing
        node = LibraryNode(
            organization_id=organization_id,
            source_id=source_id,
            parent_id=parent.id,
            external_id=external_id,
            kind="folder",
            name=remote.name,
            mime_type=f"application/x-notion-{remote.kind}" if remote.kind in {"page", "database", "data_source"} else None,
            source_url=None,
        )
        self.session.add(node)
        self.session.flush()
        return node

    def _by_external(self, *, source_id: UUID, external_id: str) -> LibraryNode | None:
        return self.session.scalar(
            select(LibraryNode).where(
                LibraryNode.source_id == source_id,
                LibraryNode.external_id == external_id,
            )
        )

    def _remove_empty_folders(
        self, *, source_id: UUID, preserved_external_ids: set[str] | None = None,
        candidate_ids: set[UUID] | None = None,
    ) -> None:
        """Prune only orphaned folder metadata, never a source root.

        With ``candidate_ids`` only those folders and, once emptied, their
        ancestors are considered, so folders of other spaces stay untouched.
        """
        while True:
            occupied_parent_ids = set(
                self.session.scalars(
                    select(LibraryNode.parent_id)
                    .where(LibraryNode.source_id == source_id, LibraryNode.parent_id.is_not(None))
                    .distinct()
                )
            )
            empty = [
                node
                for node in self.session.scalars(
                    select(LibraryNode).where(LibraryNode.source_id == source_id, LibraryNode.kind == "folder")
                )
                if node.id not in occupied_parent_ids
                and node.external_id not in (preserved_external_ids or set())
                and (candidate_ids is None or node.id in candidate_ids)
            ]
            if not empty:
                return
            if candidate_ids is not None:
                candidate_ids = {node.parent_id for node in empty if node.parent_id is not None}
            for node in empty:
                self.session.delete(node)
            self.session.flush()
