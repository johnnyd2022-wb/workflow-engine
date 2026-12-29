"""Repository for CRMNote and CRMTask records."""

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.crm.models.crm_note import CRMNote
from app.features.crm.models.crm_task import CRMTask


class CRMNoteRepository:
    def __init__(self, db: Session):
        self.db = db

    def create(self, org_id: UUID, contact_id: UUID, content: str, created_by_user_id: UUID | None) -> CRMNote:
        note = CRMNote(
            org_id=org_id,
            contact_id=contact_id,
            content=content,
            created_by_user_id=created_by_user_id,
        )
        self.db.add(note)
        return note

    def get_by_id(self, note_id: UUID, org_id: UUID) -> CRMNote | None:
        return self.db.query(CRMNote).filter(CRMNote.id == note_id, CRMNote.org_id == org_id).first()

    def list_for_contact(self, contact_id: UUID, org_id: UUID) -> list[CRMNote]:
        return (
            self.db.query(CRMNote)
            .filter(CRMNote.contact_id == contact_id, CRMNote.org_id == org_id)
            .order_by(CRMNote.created_at.desc())
            .all()
        )

    def update(self, note: CRMNote, content: str) -> CRMNote:
        note.content = content
        note.updated_at = utc_now()
        return note

    def delete(self, note: CRMNote) -> None:
        self.db.delete(note)


def visible_task_filter(db, org_id):
    """Apply before limits to every generic task reader, including contact and Core views."""
    from sqlalchemy import and_, true

    from app.features.compliant.service import nz_alcohol_active

    if nz_alcohol_active(db, org_id):
        return true()
    return and_(CRMTask.task_type != "tasting", ~CRMTask.tasting.any())


def hidden_tasting(db, task: CRMTask) -> bool:
    """The same rule for a task already loaded: a tasting, in an org that no longer runs NZ Alcohol."""
    from app.features.compliant.service import nz_alcohol_active

    return bool(task.task_type == "tasting" or task.tasting) and not nz_alcohol_active(db, task.org_id)


class CRMTaskRepository:
    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        org_id: UUID,
        title: str,
        contact_id: UUID | None = None,
        description: str | None = None,
        due_date=None,
        priority: str = "medium",
        task_type: str = "general",
        assigned_to_user_id: UUID | None = None,
        created_by_user_id: UUID | None = None,
    ) -> CRMTask:
        task = CRMTask(
            org_id=org_id,
            contact_id=contact_id,
            title=title,
            description=description,
            due_date=due_date,
            priority=priority,
            task_type=task_type,
            status="pending",
            assigned_to_user_id=assigned_to_user_id,
            created_by_user_id=created_by_user_id,
        )
        self.db.add(task)
        return task

    def get_by_id(self, task_id: UUID, org_id: UUID, *, lock: bool = False) -> CRMTask | None:
        """None for a tasting the org can no longer see, as for a task that isn't there."""
        query = self.db.query(CRMTask).filter(CRMTask.id == task_id, CRMTask.org_id == org_id)
        if lock:
            query = query.with_for_update().populate_existing()
        task = query.first()
        return None if task is None or hidden_tasting(self.db, task) else task

    def list_for_org(
        self,
        org_id: UUID,
        contact_id: UUID | None = None,
        status: str | None = None,
        assigned_to_user_id: UUID | None = None,
    ) -> list[CRMTask]:
        q = self.db.query(CRMTask).filter(CRMTask.org_id == org_id, visible_task_filter(self.db, org_id))
        if contact_id:
            q = q.filter(CRMTask.contact_id == contact_id)
        if status:
            q = q.filter(CRMTask.status == status)
        if assigned_to_user_id:
            q = q.filter(CRMTask.assigned_to_user_id == assigned_to_user_id)
        return q.order_by(CRMTask.due_date.asc().nulls_last(), CRMTask.created_at.desc()).all()

    def dashboard_open_tasks(self, org_id: UUID) -> list[dict]:
        """Only the open-task fields Home uses, with customer names in one query."""
        from app.features.crm.models.xero_contact import XeroContact

        rows = (
            self.db.query(
                CRMTask.id,
                CRMTask.title,
                CRMTask.due_date,
                CRMTask.priority,
                CRMTask.status,
                XeroContact.name.label("contact_name"),
                ((CRMTask.task_type == "tasting") | CRMTask.tasting.any()).label("is_tasting"),
            )
            .outerjoin(
                XeroContact,
                (XeroContact.id == CRMTask.contact_id) & (XeroContact.org_id == org_id),
            )
            .filter(
                CRMTask.org_id == org_id,
                CRMTask.status.in_(("pending", "in_progress")),
            )
            .order_by(CRMTask.due_date.asc().nulls_last(), CRMTask.created_at.desc())
            .all()  # Counts and date series require every open task, never archived task history.
        )
        # Keep ordinary Home requests at their four-query projection. The scalar
        # relationship check is part of the task query, with no ORM hydration/N+1.
        # There is no pagination/limit here: filter before the caller counts tasks.
        if any(row.is_tasting for row in rows):
            from app.features.compliant.service import nz_alcohol_active

            if not nz_alcohol_active(self.db, org_id):
                rows = [row for row in rows if not row.is_tasting]
        return [
            {
                "id": str(row.id),
                "title": row.title,
                "due_date": row.due_date.isoformat() if row.due_date else None,
                "priority": row.priority,
                "status": row.status,
                "contact_name": row.contact_name,
            }
            for row in rows
        ]

    @staticmethod
    def refuse_tasting(task: CRMTask) -> None:
        if task.tasting:
            raise ValueError("Edit this tasting at /crm/tasks?task_id=" + str(task.id))

    def update(self, task: CRMTask, **fields) -> CRMTask:
        self.refuse_tasting(task)
        was = task.status
        for k, v in fields.items():
            setattr(task, k, v)
        # Only a change of status touches the date: any other edit, saved from what was read before somebody else
        # finished the task, would clear theirs.
        if task.status == "completed":
            if was != "completed" or not task.completed_at:  # finished again: not the date it was finished before
                task.completed_at = utc_now()
        elif was == "completed":
            task.completed_at = None
        task.updated_at = utc_now()
        return task

    def delete(self, task: CRMTask) -> None:
        if task.tasting:
            raise ValueError("Cancel this tasting at /crm/tasks?task_id=" + str(task.id))
        self.db.delete(task)
