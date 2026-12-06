"""Resource bookings with administrator approval.

Flow
----
1. A faculty member or student requests a room/lab  -> booking is saved as **Pending**.
   (An administrator's own bookings are confirmed immediately.)
2. The request shows up in the administrator's "Resource requests" panel.
3. The administrator approves it (-> **Confirmed**) or rejects it (-> **Rejected**,
   with an optional note).
4. The requester sees the decision (a confirmation / rejection notice) the next
   time the app polls, and in "My bookings".

Only **Confirmed** bookings occupy a room, so a pending request never blocks
anyone; the clash check is repeated when the administrator approves.
"""
from datetime import date as date_type, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import models, schemas
from ..database import get_db
from ..security import get_current_user, require_admin

router = APIRouter(prefix="/api/bookings", tags=["bookings"])

ACTIVE_STATUSES = ("Pending", "Confirmed")


def _confirmed_clash(db: Session, room_id: str, day, slot: str, exclude_id: int | None = None):
    q = db.query(models.Booking).filter(
        models.Booking.room_id == room_id,
        models.Booking.date == day,
        models.Booking.time_slot == slot,
        models.Booking.status == "Confirmed",
    )
    if exclude_id is not None:
        q = q.filter(models.Booking.id != exclude_id)
    return q.first()


def _admin_view(b: models.Booking) -> dict:
    out = schemas.BookingOut.model_validate(b).model_dump()
    out.update(
        requester_name=b.user.name if b.user else None,
        requester_email=b.user.email if b.user else None,
        requester_role=b.user.role if b.user else None,
        requester_department=b.user.department if b.user else None,
        room_type=b.resource.room_type if b.resource else None,
        building_name=b.resource.building_name if b.resource else None,
    )
    return out


@router.post("", response_model=schemas.BookingOut)
def create_booking(
    payload: schemas.BookingCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    if payload.date < date_type.today():
        raise HTTPException(status_code=400, detail="Pick today or a future date")

    # Resolve a candidate room: either an exact room_id, or the lowest-utilization
    # non-maintenance room matching building/type that is free in that slot.
    room = None
    if payload.room_id:
        room = db.query(models.Resource).filter(models.Resource.room_id == payload.room_id).first()
        if not room:
            raise HTTPException(status_code=404, detail="Resource not found")
    else:
        q = db.query(models.Resource).filter(models.Resource.maintenance_status != "Under Repair")
        if payload.building_name:
            q = q.filter(models.Resource.building_name == payload.building_name)
        if payload.room_type:
            q = q.filter(models.Resource.room_type == payload.room_type)
        taken = (
            db.query(models.Booking.room_id)
            .filter(
                models.Booking.date == payload.date,
                models.Booking.time_slot == payload.time_slot,
                models.Booking.status == "Confirmed",
            )
        )
        room = q.filter(~models.Resource.room_id.in_(taken)).order_by(models.Resource.avg_utilization.asc()).first()
        if not room:
            raise HTTPException(
                status_code=404,
                detail="No free resource matches that building/type for the chosen date and time slot",
            )

    if room.maintenance_status == "Under Repair":
        raise HTTPException(status_code=409, detail=f"{room.room_id} is under repair and cannot be booked")

    # Only Confirmed bookings block a room.
    if _confirmed_clash(db, room.room_id, payload.date, payload.time_slot):
        raise HTTPException(status_code=409, detail=f"{room.room_id} is already booked on {payload.date} at {payload.time_slot}")

    # Don't let the same person send the same request twice.
    dup = (
        db.query(models.Booking)
        .filter(
            models.Booking.user_id == user.id,
            models.Booking.room_id == room.room_id,
            models.Booking.date == payload.date,
            models.Booking.time_slot == payload.time_slot,
            models.Booking.status.in_(ACTIVE_STATUSES),
        )
        .first()
    )
    if dup:
        raise HTTPException(status_code=409, detail=f"You already have a {dup.status.lower()} request for {room.room_id} at that time")

    is_admin = user.role == "administrator"
    booking = models.Booking(
        user_id=user.id,
        room_id=room.room_id,
        date=payload.date,
        time_slot=payload.time_slot,
        purpose=payload.purpose,
        status="Confirmed" if is_admin else "Pending",   # faculty / students need approval
        decision_seen=True,
    )
    if is_admin:
        booking.reviewed_by = user.id
        booking.reviewed_at = datetime.now(timezone.utc)
    db.add(booking)
    db.commit()
    db.refresh(booking)
    return booking


@router.get("/mine", response_model=list[schemas.BookingOut])
def my_bookings(db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    return (
        db.query(models.Booking)
        .filter(models.Booking.user_id == user.id, models.Booking.source != "timetable")
        .order_by(models.Booking.created_at.desc())
        .all()
    )


@router.post("/mine/ack")
def acknowledge_decisions(db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """The requester has been shown the administrator's decisions - stop notifying."""
    n = (
        db.query(models.Booking)
        .filter(models.Booking.user_id == user.id, models.Booking.decision_seen == False)  # noqa: E712
        .update({"decision_seen": True}, synchronize_session=False)
    )
    db.commit()
    return {"acknowledged": n}


@router.get("/pending-count")
def pending_count(db: Session = Depends(get_db), _admin: models.User = Depends(require_admin)):
    n = db.query(models.Booking).filter(models.Booking.status == "Pending", models.Booking.source != "timetable").count()
    return {"count": n}


@router.get("")
def all_bookings(
    status: str | None = None,
    db: Session = Depends(get_db),
    _admin: models.User = Depends(require_admin),
):
    q = db.query(models.Booking).filter(models.Booking.source != "timetable")
    if status:
        q = q.filter(models.Booking.status == status)
    # Oldest pending request first so nothing gets buried; everything else newest first.
    order = models.Booking.created_at.asc() if status == "Pending" else models.Booking.created_at.desc()
    return [_admin_view(b) for b in q.order_by(order).limit(200).all()]


def _get_pending(db: Session, booking_id: int) -> models.Booking:
    booking = db.query(models.Booking).filter(models.Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Request not found")
    if booking.status != "Pending":
        raise HTTPException(status_code=409, detail=f"This request is already {booking.status.lower()}")
    return booking


@router.post("/{booking_id}/approve", response_model=schemas.BookingOut)
def approve_booking(
    booking_id: int,
    payload: schemas.ReviewPayload | None = None,
    db: Session = Depends(get_db),
    admin: models.User = Depends(require_admin),
):
    booking = _get_pending(db, booking_id)
    room = db.query(models.Resource).filter(models.Resource.room_id == booking.room_id).first()
    if room and room.maintenance_status == "Under Repair":
        raise HTTPException(status_code=409, detail=f"{booking.room_id} is under repair - reject this request instead")
    if _confirmed_clash(db, booking.room_id, booking.date, booking.time_slot, exclude_id=booking.id):
        raise HTTPException(
            status_code=409,
            detail=f"{booking.room_id} was already approved for someone else on {booking.date} at {booking.time_slot} - reject this request instead",
        )
    booking.status = "Confirmed"
    booking.review_note = (payload.note.strip() if payload and payload.note else None) or None
    booking.reviewed_by = admin.id
    booking.reviewed_at = datetime.now(timezone.utc)
    booking.decision_seen = False        # requester gets a confirmation notice
    db.commit()
    db.refresh(booking)
    return booking


@router.post("/{booking_id}/reject", response_model=schemas.BookingOut)
def reject_booking(
    booking_id: int,
    payload: schemas.ReviewPayload | None = None,
    db: Session = Depends(get_db),
    admin: models.User = Depends(require_admin),
):
    booking = _get_pending(db, booking_id)
    booking.status = "Rejected"
    booking.review_note = (payload.note.strip() if payload and payload.note else None) or None
    booking.reviewed_by = admin.id
    booking.reviewed_at = datetime.now(timezone.utc)
    booking.decision_seen = False
    db.commit()
    db.refresh(booking)
    return booking


@router.delete("/{booking_id}")
def cancel_booking(booking_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    booking = db.query(models.Booking).filter(models.Booking.id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.user_id != user.id and user.role != "administrator":
        raise HTTPException(status_code=403, detail="Not your booking")
    if booking.status in ACTIVE_STATUSES:
        booking.status = "Cancelled"
        db.commit()
    return {"ok": True}
