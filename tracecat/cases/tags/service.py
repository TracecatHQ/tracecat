import uuid
from collections.abc import Sequence

from slugify import slugify
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import NoResultFound

from tracecat.cases.enums import CaseEventType
from tracecat.cases.event_schemas import TagAddedEvent, TagRemovedEvent
from tracecat.cases.events import CaseEventsService
from tracecat.db.models import Case, CaseTag, CaseTagLink, CaseTrigger
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers import CaseTagID
from tracecat.managed_resources.guard import ensure_unmanaged, hold_for_customer_write
from tracecat.service import BaseWorkspaceService
from tracecat.tags.schemas import TagCreate, TagUpdate
from tracecat.workspace_sync.enums import SyncResourceType


class CaseTagsService(BaseWorkspaceService):
    service_name = "case_tags"

    async def _get_case(self, case_id: uuid.UUID) -> Case:
        workspace_id = self.role.workspace_id
        if workspace_id is None:
            raise ValueError("Workspace ID is required")

        # Locked so a tag change and a case delete take turns: the delete's
        # final snapshot then agrees with the tag events before it.
        stmt = (
            select(Case)
            .where(
                Case.workspace_id == workspace_id,
                Case.id == case_id,
            )
            .with_for_update(key_share=True)
        )
        result = await self.session.execute(stmt)
        case = result.scalar_one_or_none()
        if case is None:
            raise TracecatNotFoundError(f"Case {case_id} not found in this workspace.")
        return case

    async def _create_tag_event(
        self,
        *,
        case: Case,
        tag: CaseTag,
        event_type: CaseEventType,
    ) -> None:
        match event_type:
            case CaseEventType.TAG_ADDED:
                payload = TagAddedEvent(
                    tag_id=tag.id,
                    tag_ref=tag.ref,
                    tag_name=tag.name,
                )
            case CaseEventType.TAG_REMOVED:
                payload = TagRemovedEvent(
                    tag_id=tag.id,
                    tag_ref=tag.ref,
                    tag_name=tag.name,
                )
            case _:
                raise ValueError(f"Unsupported tag event type: {event_type}")

        events_service = CaseEventsService(session=self.session, role=self.role)
        await events_service.create_event(case=case, event=payload)

    async def list_workspace_tags(self) -> Sequence[CaseTag]:
        """List all tags available in the current workspace."""
        workspace_id = self.role.workspace_id
        if workspace_id is None:
            raise ValueError("Workspace ID is required")

        stmt = select(CaseTag).where(CaseTag.workspace_id == workspace_id)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_tag(self, tag_id: CaseTagID) -> CaseTag:
        """Get a case tag by ID scoped to the current workspace."""
        workspace_id = self.role.workspace_id
        if workspace_id is None:
            raise ValueError("Workspace ID is required")

        stmt = select(CaseTag).where(
            CaseTag.workspace_id == workspace_id,
            CaseTag.id == tag_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def get_tag_by_ref(self, ref: str) -> CaseTag:
        """Get a case tag by its slug reference."""
        workspace_id = self.role.workspace_id
        if workspace_id is None:
            raise ValueError("Workspace ID is required")

        stmt = select(CaseTag).where(
            CaseTag.workspace_id == workspace_id,
            CaseTag.ref == ref,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one()

    async def get_tag_by_ref_or_id(self, tag_identifier: str) -> CaseTag:
        """Get a case tag by either UUID or slug; gracefully handle free-form names."""
        try:
            tag_uuid = uuid.UUID(tag_identifier)
        except ValueError:
            candidates: list[str] = []
            if tag_identifier:
                candidates.append(tag_identifier)
                slug = slugify(tag_identifier)
                if slug and slug not in candidates:
                    candidates.append(slug)
            else:
                candidates.append(tag_identifier)

            last_error: NoResultFound | None = None
            for candidate in candidates:
                try:
                    return await self.get_tag_by_ref(candidate)
                except NoResultFound as exc:
                    last_error = exc
                    continue

            checked = ", ".join([repr(candidate) for candidate in candidates])
            raise NoResultFound(
                f"Case tag '{tag_identifier}' not found. Checked refs: {checked}. "
                "Ensure the tag exists or provide its UUID."
            ) from last_error

        try:
            return await self.get_tag(tag_uuid)
        except NoResultFound as exc:
            raise NoResultFound(
                f"Case tag ID '{tag_identifier}' not found in this workspace."
            ) from exc

    async def create_tag(self, params: TagCreate) -> CaseTag:
        """Create a new case tag in the current workspace."""
        workspace_id = self.role.workspace_id
        if workspace_id is None:
            raise ValueError("Workspace ID is required")
        await hold_for_customer_write(self.session, workspace_id)

        ref = slugify(params.name)

        existing = await self.session.execute(
            select(CaseTag).where(
                CaseTag.workspace_id == workspace_id, CaseTag.ref == ref
            )
        )
        if existing.one_or_none():
            raise ValueError(f"Case tag with slug '{ref}' already exists")

        tag = CaseTag(
            name=params.name,
            ref=ref,
            workspace_id=workspace_id,
            color=params.color,
        )
        self.session.add(tag)
        await self.session.commit()
        await self.session.refresh(tag)
        return tag

    async def _create_tag_if_missing(self, name: str) -> CaseTag:
        await hold_for_customer_write(self.session, self.workspace_id)
        params = TagCreate(name=name)
        ref = slugify(params.name)
        # Concurrent requests may create the same tag; reuse whichever won.
        await self.session.execute(
            pg_insert(CaseTag)
            .values(
                name=params.name,
                ref=ref,
                workspace_id=self.workspace_id,
            )
            .on_conflict_do_nothing()
        )
        # A synced tag can hold this name under a different ref.
        result = await self.session.scalars(
            select(CaseTag)
            .where(
                CaseTag.workspace_id == self.workspace_id,
                or_(CaseTag.ref == ref, CaseTag.name == params.name),
            )
            .order_by((CaseTag.ref == ref).desc())
            .limit(1)
        )
        return result.one()

    async def update_tag(self, tag: CaseTag, params: TagUpdate) -> CaseTag:
        """Update an existing case tag."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_TAG,
            local_id=tag.id,
        )
        original_ref = tag.ref
        if params.name and params.name != tag.name:
            new_ref = slugify(params.name)
            if new_ref != tag.ref:
                workspace_id = tag.workspace_id
                if workspace_id is None:
                    raise ValueError("Case tag workspace is required")

                existing = await self.session.execute(
                    select(CaseTag).where(
                        CaseTag.workspace_id == workspace_id,
                        CaseTag.ref == new_ref,
                        CaseTag.id != tag.id,
                    )
                )
                if existing.one_or_none():
                    raise ValueError(f"Case tag with slug '{new_ref}' already exists")

                tag.ref = new_ref

        for key, value in params.model_dump(exclude_unset=True).items():
            setattr(tag, key, value)

        if original_ref != tag.ref:
            workspace_id = tag.workspace_id
            if workspace_id is None:
                raise ValueError("Case tag workspace is required")
            await self._update_case_trigger_tag_filters(
                workspace_id, original_ref, tag.ref
            )

        await self.session.commit()
        await self.session.refresh(tag)
        return tag

    async def _update_case_trigger_tag_filters(
        self, workspace_id: uuid.UUID, old_ref: str, new_ref: str
    ) -> None:
        stmt = select(CaseTrigger).where(CaseTrigger.workspace_id == workspace_id)
        result = await self.session.execute(stmt)
        triggers = result.scalars().all()

        for trigger in triggers:
            if not trigger.tag_filters or old_ref not in trigger.tag_filters:
                continue

            updated_filters = [
                new_ref if ref == old_ref else ref for ref in trigger.tag_filters
            ]
            # Deduplicate while preserving order
            seen: set[str] = set()
            deduped: list[str] = []
            for ref in updated_filters:
                if ref in seen:
                    continue
                seen.add(ref)
                deduped.append(ref)
            trigger.tag_filters = deduped
            self.session.add(trigger)

    async def delete_tag(self, tag: CaseTag) -> None:
        """Delete a case tag definition.

        Each case that had the tag gets a tag removed event in the same
        transaction. These start no case triggers: removing a definition is a
        configuration change, not a change someone made to the case.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_TAG,
            local_id=tag.id,
        )
        # Lock the tag, then its links, before reading them: a concurrent link
        # waits for this delete, and a concurrent unlink finishes first and
        # drops out of the list, so each removal is recorded once.
        locked = await self.session.scalar(
            select(CaseTag.id)
            .where(CaseTag.id == tag.id, CaseTag.workspace_id == self.workspace_id)
            .with_for_update()
        )
        if locked is None:
            # Deleted concurrently: nothing is left to record or delete.
            return
        # A concurrent rename committed before the lock; record its ref.
        await self.session.refresh(tag)
        case_ids = await self.session.scalars(
            select(CaseTagLink.case_id)
            .join(Case, Case.id == CaseTagLink.case_id)
            .where(
                CaseTagLink.tag_id == tag.id,
                Case.workspace_id == self.workspace_id,
            )
            .order_by(CaseTagLink.case_id)
            .with_for_update(of=CaseTagLink)
        )
        await CaseEventsService(
            session=self.session, role=self.role
        ).record_removed_values(
            [
                (
                    case_id,
                    TagRemovedEvent(tag_id=tag.id, tag_ref=tag.ref, tag_name=tag.name),
                )
                for case_id in case_ids
            ]
        )
        await self.session.delete(tag)
        await self.session.commit()

    async def list_tags_for_case(self, case_id: uuid.UUID) -> Sequence[CaseTag]:
        """List all tags attached to a specific case."""
        stmt = (
            select(CaseTag)
            .join(CaseTagLink, CaseTagLink.tag_id == CaseTag.id)
            .join(Case, Case.id == CaseTagLink.case_id)
            .where(
                CaseTagLink.case_id == case_id,
                Case.workspace_id == self.workspace_id,
                CaseTag.workspace_id == self.workspace_id,
            )
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_case_tag(
        self, case_id: uuid.UUID, tag_id: CaseTagID
    ) -> CaseTagLink | None:
        """Get a case tag association."""
        stmt = (
            select(CaseTagLink)
            .join(Case, Case.id == CaseTagLink.case_id)
            .join(CaseTag, CaseTag.id == CaseTagLink.tag_id)
            .where(
                CaseTagLink.case_id == case_id,
                CaseTagLink.tag_id == tag_id,
                Case.workspace_id == self.workspace_id,
                CaseTag.workspace_id == self.workspace_id,
            )
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def add_case_tag(
        self,
        case_id: uuid.UUID,
        tag_identifier: str,
        *,
        create_if_missing: bool = False,
    ) -> CaseTag:
        """Add a tag to a case by ID or ref.

        Args:
            case_id: The case UUID.
            tag_identifier: The tag ID (UUID), ref, or name.
            create_if_missing: If True, create the tag if it doesn't exist.

        Returns:
            The tag that was added.
        """
        case = await self._get_case(case_id)
        tag = await self.resolve_tag(
            tag_identifier, create_if_missing=create_if_missing
        )
        if not await self.link_tag(case, tag):
            return tag

        await self.session.commit()
        await self.session.refresh(tag)
        return tag

    async def resolve_tag(
        self, tag_identifier: str, *, create_if_missing: bool = False
    ) -> CaseTag:
        """Resolve a tag by ID, ref, or name without committing.

        Raises:
            NoResultFound: If the tag doesn't exist and ``create_if_missing`` is
                false.
        """
        try:
            return await self.get_tag_by_ref_or_id(tag_identifier)
        except NoResultFound:
            if not create_if_missing:
                raise
            return await self._create_tag_if_missing(tag_identifier)

    async def resolve_tags(
        self, tag_identifiers: Sequence[str], *, create_if_missing: bool = False
    ) -> list[CaseTag]:
        """Resolve and lock several tags without committing, in the order given.

        Missing tags are created in ref order. A caller that holds its new tag
        rows until a later commit then can't deadlock with another caller
        creating the same tags in a different order.

        Every tag is then locked ``FOR KEY SHARE``, the lock linking it to a case
        takes anyway. Taking it before the caller writes anything else means a
        workspace import that renames the tag and then alters case fields waits
        for the caller instead of deadlocking with it.
        """
        resolved: dict[str, CaseTag] = {}
        for identifier in sorted(set(tag_identifiers), key=lambda t: (slugify(t), t)):
            resolved[identifier] = await self.resolve_tag(
                identifier, create_if_missing=create_if_missing
            )
        if resolved:
            await self.session.execute(
                select(CaseTag.id)
                .where(CaseTag.id.in_({tag.id for tag in resolved.values()}))
                .order_by(CaseTag.id)
                .with_for_update(read=True, key_share=True)
            )
        return [resolved[identifier] for identifier in tag_identifiers]

    async def link_tag(self, case: Case, tag: CaseTag) -> bool:
        """Link a tag to a case and record a ``TAG_ADDED`` event without committing.

        Returns:
            Whether the link was new. Concurrent adds of the same tag keep the
            first link and its event.
        """
        linked = await self.session.scalar(
            pg_insert(CaseTagLink)
            .values(case_id=case.id, tag_id=tag.id)
            .on_conflict_do_nothing()
            .returning(CaseTagLink.tag_id)
        )
        if linked is None:
            return False

        await self._create_tag_event(
            case=case, tag=tag, event_type=CaseEventType.TAG_ADDED
        )
        return True

    async def remove_case_tag(self, case_id: uuid.UUID, tag_identifier: str) -> None:
        """Remove a tag from a case by ID or ref."""
        case = await self._get_case(case_id)
        tag = await self.get_tag_by_ref_or_id(tag_identifier)

        case_tag = await self.get_case_tag(case_id, tag.id)
        if not case_tag:
            raise TracecatNotFoundError(
                f"Tag {tag_identifier} not found on case {case_id}"
            )
        await self.session.delete(case_tag)
        await self._create_tag_event(
            case=case, tag=tag, event_type=CaseEventType.TAG_REMOVED
        )
        await self.session.commit()
