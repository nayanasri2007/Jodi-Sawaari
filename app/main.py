import hashlib
import random
import secrets
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, or_, and_
from sqlalchemy.orm import Session

from app.database import engine, Base, get_db, ensure_columns, SessionLocal
from app import models, schemas
from app.matching import is_match, haversine_km, gender_allowed, PICKUP_RADIUS_KM, DROP_RADIUS_KM

app = FastAPI(title="Jodi Sawaari", description="Share the ride, split the fare")

Base.metadata.create_all(bind=engine)
ensure_columns()

BASE_DIR = Path(__file__).resolve().parent.parent

# ---------- Rules ----------
IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving
WAIT_LIMIT_MIN = 10          # how long a "leave now" ride waits for a co-rider
IMMEDIATE_WINDOW_MIN = 30    # rides leaving within this many minutes count as "leave now"
INVITE_TTL_SEC = 90          # invited riders have this long to answer
DRIVER_WAIT_SEC = 40         # real drivers get this long before a sample driver steps in
SAMPLE_DELAY_SEC = 6         # pause before a sample driver is assigned (no real driver online)
TRIP_LINK_HOURS = 24
JOINED = ("organizer", "accepted")


def now_ist():
    return datetime.now(IST).replace(tzinfo=None)


# ---------- Sample drivers (clearly fake, for demos) ----------
SAMPLE_DRIVERS = [
    ("Ravi Kumar", "0000000001", "Maruti Dzire (White)", "TS 00 XX 0001", 8, 4.8),
    ("Suresh Reddy", "0000000002", "Hyundai Aura (Silver)", "TS 00 XX 0002", 12, 4.9),
    ("Imran Shaikh", "0000000003", "Toyota Etios (White)", "TS 00 XX 0003", 5, 4.7),
    ("Lakshmi Narayana", "0000000004", "Tata Tigor (Blue)", "TS 00 XX 0004", 15, 4.9),
    ("Anil Chowdary", "0000000005", "Maruti Ertiga (Grey)", "TS 00 XX 0005", 10, 4.6),
    ("Mohammed Rafi", "0000000006", "Honda Amaze (Red)", "TS 00 XX 0006", 7, 4.8),
    ("Venkatesh Goud", "0000000007", "Hyundai Xcent (White)", "TS 00 XX 0007", 18, 5.0),
    ("Srinivas Rao", "0000000008", "Tata Indica (Silver)", "TS 00 XX 0008", 9, 4.7),
]


def seed_drivers():
    """Make sure every sample driver exists (adds any that are missing)."""
    db = SessionLocal()
    try:
        have = {p for (p,) in db.query(models.Driver.phone).filter(models.Driver.is_sample == True).all()}  # noqa: E712
        for name, phone, car, plate, years, rating in SAMPLE_DRIVERS:
            if phone not in have:
                db.add(models.Driver(name=name, phone=phone, car_model=car, car_number=plate,
                                     experience_years=years, rating=rating, is_sample=True, is_online=True))
        db.commit()
    finally:
        db.close()


seed_drivers()


# ---------- Ride request helpers ----------
def is_immediate(r):
    if r.created_at is None:
        return False
    return (r.depart_time - r.created_at) <= timedelta(minutes=IMMEDIATE_WINDOW_MIN)


def seconds_left(r):
    if r.status != "open" or not is_immediate(r):
        return None
    elapsed = (now_ist() - r.created_at).total_seconds()
    return max(0, int(WAIT_LIMIT_MIN * 60 - elapsed))


def reopen(r, now):
    """Put a request back to searching, with a fresh wait timer."""
    r.status = "open"
    r.created_at = now
    if r.depart_time < now:
        r.depart_time = now


def expire_stale(db: Session):
    now = now_ist()
    changed = False
    for r in db.query(models.RideRequest).filter(models.RideRequest.status == "open").all():
        departure_passed = now > r.depart_time + timedelta(minutes=r.flexibility_minutes)
        waited_too_long = is_immediate(r) and (now - r.created_at) > timedelta(minutes=WAIT_LIMIT_MIN)
        if departure_passed or waited_too_long:
            r.status = "expired"
            changed = True
    if changed:
        db.commit()


def request_out(r):
    out = schemas.RideRequestOut.model_validate(r)
    out.wait_seconds_left = seconds_left(r)
    return out


def blocked_pair(db: Session, a: int, b: int):
    return db.query(models.Block).filter(or_(
        and_(models.Block.blocker_id == a, models.Block.blocked_id == b),
        and_(models.Block.blocker_id == b, models.Block.blocked_id == a),
    )).first() is not None


# ---------- Group helpers ----------
def members_of(db: Session, group_id: int):
    return (db.query(models.GroupMember).filter(models.GroupMember.group_id == group_id)
            .order_by(models.GroupMember.id).all())


def get_member(db: Session, group_id: int, request_id: int):
    return db.query(models.GroupMember).filter(
        models.GroupMember.group_id == group_id, models.GroupMember.request_id == request_id).first()


def finalize_group(db: Session, g):
    """Once every invited rider has answered, confirm the group or cancel it."""
    ms = members_of(db, g.id)
    if any(m.status == "invited" for m in ms):
        return
    now = now_ist()
    joined = [m for m in ms if m.status in JOINED]
    if len(joined) >= 2:
        g.status = "confirmed"
        g.confirmed_at = now
        for m in joined:
            r = db.get(models.RideRequest, m.request_id)
            if r:
                r.status = "matched"
    else:
        g.status = "cancelled"
        for m in ms:
            r = db.get(models.RideRequest, m.request_id)
            if r and r.status in ("organizing", "invited"):
                reopen(r, now)
    db.commit()


def resolve_pending(db: Session):
    """Invitations that nobody answered in time count as declined."""
    now = now_ist()
    for g in db.query(models.RideGroup).filter(models.RideGroup.status == "pending").all():
        if g.created_at and (now - g.created_at).total_seconds() > INVITE_TTL_SEC:
            for m in members_of(db, g.id):
                if m.status == "invited":
                    m.status = "declined"
                    m.responded_at = now
                    r = db.get(models.RideRequest, m.request_id)
                    if r and r.status == "invited":
                        reopen(r, now)
            finalize_group(db, g)
    db.commit()


def maybe_assign_driver(db: Session, g):
    """Give real drivers a short window to accept, otherwise assign the sample driver with the fewest rides."""
    if g.status != "confirmed" or g.driver_id:
        return
    now = now_ist()
    real = db.query(models.Driver).filter(
        models.Driver.is_sample == False, models.Driver.is_online == True,  # noqa: E712
        models.Driver.last_seen >= now - timedelta(seconds=90)).count()
    waited = (now - (g.confirmed_at or now)).total_seconds()
    limit = SAMPLE_DELAY_SEC if real == 0 else DRIVER_WAIT_SEC
    if waited >= limit:
        samples = db.query(models.Driver).filter(models.Driver.is_sample == True).all()  # noqa: E712
        if samples:
            def used(d):
                return db.query(func.count(models.RideGroup.id)).filter(models.RideGroup.driver_id == d.id).scalar() or 0
            pick = min(samples, key=lambda d: (used(d), random.random()))
            g.driver_id = pick.id
            g.driver_assigned_at = now
            g.status = "assigned"
            db.commit()


def group_view(db: Session, g, request_id: int):
    ms = members_of(db, g.id)
    me = next((m for m in ms if m.request_id == request_id), None)
    if not me:
        raise HTTPException(status_code=404, detail="Ride not found")
    out_members = []
    for m in ms:
        u = db.get(models.User, m.user_id)
        r = db.get(models.RideRequest, m.request_id)
        out_members.append(schemas.MemberOut(
            member_id=m.id, name=u.name, rating=u.rating, status=m.status,
            is_organizer=(m.status == "organizer"), is_me=(m.id == me.id),
            pickup_label=r.pickup_label or "", drop_label=r.drop_label or ""))
    joined = [m for m in ms if m.status in JOINED]
    potential = [m for m in ms if m.status != "declined"]
    org = next((m for m in ms if m.status == "organizer"), ms[0])
    ou = db.get(models.User, org.user_id)
    rc, pc = max(len(joined), 1), max(len(potential), 1)
    secs = None
    if g.status == "pending" and g.created_at:
        secs = max(0, int(INVITE_TTL_SEC - (now_ist() - g.created_at).total_seconds()))
    driver = db.get(models.Driver, g.driver_id) if g.driver_id else None
    rated = db.query(models.Rating).filter(
        models.Rating.group_id == g.id, models.Rating.rater_user_id == me.user_id).first() is not None
    return schemas.GroupOut(
        id=g.id, status=g.status, total_fare=g.total_fare, rider_count=rc, potential_count=pc,
        fare_per_rider=round(g.total_fare / rc, 2), fare_if_all_join=round(g.total_fare / pc, 2),
        seconds_left=secs, my_status=me.status, is_organizer=(me.status == "organizer"),
        organizer_name=ou.name, organizer_rating=ou.rating, my_member_id=me.id, members=out_members,
        driver=schemas.DriverPublic.model_validate(driver) if driver else None, rated=rated)


def recompute_rating(db: Session, target_type: str, target_id: int):
    n, s = db.query(func.count(models.Rating.id), func.coalesce(func.sum(models.Rating.stars), 0)).filter(
        models.Rating.target_type == target_type, models.Rating.target_id == target_id).one()
    value = round((15 + s) / (3 + n), 2)   # starts at 5.0 and moves as ratings arrive
    if target_type == "user":
        u = db.get(models.User, target_id)
        if u:
            u.rating = value
    else:
        d = db.get(models.Driver, target_id)
        if d and not d.is_sample:
            d.rating = value


@app.get("/health")
def health():
    return {"status": "ok"}


# =====================  USERS  =====================

@app.post("/users", response_model=schemas.UserOut)
def create_user(user: schemas.UserCreate, db: Session = Depends(get_db)):
    if db.query(models.User).filter(models.User.phone == user.phone).first():
        raise HTTPException(status_code=400, detail="Phone number already registered")
    new_user = models.User(**user.model_dump())
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user


@app.post("/users/login", response_model=schemas.UserOut)
def login_or_signup(user: schemas.UserCreate, db: Session = Depends(get_db)):
    existing = db.query(models.User).filter(models.User.phone == user.phone).first()
    if existing:
        return existing
    new_user = models.User(**user.model_dump())
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user


# =====================  RIDE REQUESTS  =====================

@app.post("/ride-requests", response_model=schemas.RideRequestOut)
def create_ride_request(req: schemas.RideRequestCreate, db: Session = Depends(get_db)):
    user = db.get(models.User, req.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if req.preference == "women_only" and user.gender != "female":
        raise HTTPException(status_code=400, detail="Women-only rides are for women")
    if req.preference == "men_only" and user.gender != "male":
        raise HTTPException(status_code=400, detail="Men-only rides are for men")

    # A person can only have one open request: cancel their older ones
    db.query(models.RideRequest).filter(
        models.RideRequest.user_id == req.user_id, models.RideRequest.status == "open",
    ).update({"status": "cancelled"})

    new_req = models.RideRequest(**req.model_dump(), created_at=now_ist())
    db.add(new_req)
    db.commit()
    db.refresh(new_req)
    return request_out(new_req)


@app.get("/ride-requests/{request_id}", response_model=schemas.RideRequestOut)
def get_request_status(request_id: int, db: Session = Depends(get_db)):
    resolve_pending(db)
    expire_stale(db)
    r = db.get(models.RideRequest, request_id)
    if not r:
        raise HTTPException(status_code=404, detail="Ride request not found")
    return request_out(r)


@app.get("/ride-requests/{request_id}/matches", response_model=list[schemas.MatchOut])
def find_matches(request_id: int, db: Session = Depends(get_db)):
    resolve_pending(db)
    expire_stale(db)
    my_req = db.get(models.RideRequest, request_id)
    if not my_req:
        raise HTTPException(status_code=404, detail="Ride request not found")
    if my_req.status != "open":
        raise HTTPException(status_code=400, detail="This ride request is no longer open")
    me = db.get(models.User, my_req.user_id)

    others = (db.query(models.RideRequest)
              .filter(models.RideRequest.status == "open")
              .filter(models.RideRequest.user_id != my_req.user_id).all())
    matches = []
    for other in others:
        other_user = db.get(models.User, other.user_id)
        if blocked_pair(db, me.id, other_user.id):
            continue
        if is_match(my_req, me.gender, other, other_user.gender):
            matches.append(schemas.MatchOut(
                id=other.id, rider_name=other_user.name, rider_rating=other_user.rating,
                preference=other.preference, depart_time=other.depart_time,
                pickup_label=other.pickup_label or "", drop_label=other.drop_label or ""))
    return matches


@app.get("/ride-requests/{request_id}/match-info")
def match_info(request_id: int, db: Session = Depends(get_db)):
    """Explains why other searching riders do not match yet (shown when the match list is empty)."""
    resolve_pending(db)
    expire_stale(db)
    my = db.get(models.RideRequest, request_id)
    if not my:
        raise HTTPException(status_code=404, detail="Ride request not found")
    me = db.get(models.User, my.user_id)
    others = (db.query(models.RideRequest)
              .filter(models.RideRequest.status == "open")
              .filter(models.RideRequest.user_id != my.user_id).all())
    reasons = {"pickup": 0, "drop": 0, "time": 0, "gender": 0}
    searching = 0
    for o in others:
        ou = db.get(models.User, o.user_id)
        if blocked_pair(db, me.id, ou.id):
            continue   # never reveal blocks
        searching += 1
        if not gender_allowed(my.preference, ou.gender) or not gender_allowed(o.preference, me.gender):
            reasons["gender"] += 1
        elif haversine_km(my.pickup_lat, my.pickup_lng, o.pickup_lat, o.pickup_lng) > PICKUP_RADIUS_KM:
            reasons["pickup"] += 1
        elif haversine_km(my.drop_lat, my.drop_lng, o.drop_lat, o.drop_lng) > DROP_RADIUS_KM:
            reasons["drop"] += 1
        elif abs((my.depart_time - o.depart_time).total_seconds()) / 60 > my.flexibility_minutes + o.flexibility_minutes:
            reasons["time"] += 1
    return {"others_searching": searching, "reasons": reasons}


@app.post("/ride-requests/{request_id}/extend", response_model=schemas.RideRequestOut)
def extend_request(request_id: int, db: Session = Depends(get_db)):
    r = db.get(models.RideRequest, request_id)
    if not r:
        raise HTTPException(status_code=404, detail="Ride request not found")
    if r.status not in ("open", "expired"):
        raise HTTPException(status_code=400, detail="This ride can no longer be extended")
    reopen(r, now_ist())
    db.commit()
    db.refresh(r)
    return request_out(r)


@app.post("/ride-requests/{request_id}/cancel", response_model=schemas.RideRequestOut)
def cancel_request(request_id: int, db: Session = Depends(get_db)):
    r = db.get(models.RideRequest, request_id)
    if not r:
        raise HTTPException(status_code=404, detail="Ride request not found")
    now = now_ist()
    if r.status == "organizing":
        for m in db.query(models.GroupMember).filter(models.GroupMember.request_id == r.id).all():
            g = db.get(models.RideGroup, m.group_id)
            if g and g.status == "pending":
                g.status = "cancelled"
                for o in members_of(db, g.id):
                    other = db.get(models.RideRequest, o.request_id)
                    if other and other.id != r.id and other.status in ("organizing", "invited"):
                        reopen(other, now)
    elif r.status == "invited":
        m = (db.query(models.GroupMember).filter(models.GroupMember.request_id == r.id)
             .order_by(models.GroupMember.id.desc()).first())
        r.status = "cancelled"
        if m and m.status == "invited":
            m.status = "declined"
            m.responded_at = now
            g = db.get(models.RideGroup, m.group_id)
            if g and g.status == "pending":
                finalize_group(db, g)
    elif r.status not in ("open", "expired"):
        raise HTTPException(status_code=400, detail="This ride can no longer be cancelled")
    r.status = "cancelled"
    db.commit()
    db.refresh(r)
    return request_out(r)


@app.post("/ride-requests/{request_id}/invite", response_model=schemas.GroupOut)
def invite_riders(request_id: int, data: schemas.InviteCreate, db: Session = Depends(get_db)):
    """Ask 1 to 3 matching riders to share the ride. The money is split once they accept."""
    resolve_pending(db)
    expire_stale(db)
    me_req = db.get(models.RideRequest, request_id)
    if not me_req:
        raise HTTPException(status_code=404, detail="Ride request not found")
    if me_req.status != "open":
        raise HTTPException(status_code=400, detail="Your ride is no longer searching for riders.")
    ids = data.invitee_request_ids
    if len(set(ids)) != len(ids) or request_id in ids:
        raise HTTPException(status_code=400, detail="Please choose different riders.")
    reqs = []
    for rid in ids:
        r = db.get(models.RideRequest, rid)
        if not r or r.status != "open":
            raise HTTPException(status_code=400, detail="One of those riders is no longer available.")
        reqs.append(r)
    all_reqs = [me_req] + reqs
    users = [db.get(models.User, r.user_id) for r in all_reqs]
    if len({u.id for u in users}) != len(users):
        raise HTTPException(status_code=400, detail="The same person cannot be added twice.")
    for (r1, u1), (r2, u2) in combinations(zip(all_reqs, users), 2):
        if blocked_pair(db, u1.id, u2.id) or not is_match(r1, u1.gender, r2, u2.gender):
            raise HTTPException(status_code=400, detail="These riders cannot share a ride together. Try a different combination.")

    now = now_ist()
    g = models.RideGroup(total_fare=data.total_fare, status="pending", organizer_request_id=request_id, created_at=now)
    db.add(g)
    db.flush()
    db.add(models.GroupMember(group_id=g.id, request_id=me_req.id, user_id=users[0].id, status="organizer", responded_at=now))
    me_req.status = "organizing"
    for r, u in zip(reqs, users[1:]):
        db.add(models.GroupMember(group_id=g.id, request_id=r.id, user_id=u.id, status="invited"))
        r.status = "invited"
    db.commit()
    return group_view(db, g, request_id)


@app.post("/ride-requests/{request_id}/solo", response_model=schemas.GroupOut)
def ride_alone(request_id: int, data: schemas.SoloCreate, db: Session = Depends(get_db)):
    r = db.get(models.RideRequest, request_id)
    if not r:
        raise HTTPException(status_code=404, detail="Ride request not found")
    if r.status not in ("open", "expired"):
        raise HTTPException(status_code=400, detail="This ride can no longer be booked alone")
    now = now_ist()
    g = models.RideGroup(total_fare=data.total_fare, status="confirmed", organizer_request_id=r.id,
                         created_at=now, confirmed_at=now)
    db.add(g)
    db.flush()
    db.add(models.GroupMember(group_id=g.id, request_id=r.id, user_id=r.user_id, status="organizer", responded_at=now))
    r.status = "solo"
    db.commit()
    return group_view(db, g, request_id)


@app.get("/ride-requests/{request_id}/group", response_model=schemas.GroupOut)
def request_group(request_id: int, db: Session = Depends(get_db)):
    resolve_pending(db)
    m = (db.query(models.GroupMember).filter(models.GroupMember.request_id == request_id)
         .order_by(models.GroupMember.id.desc()).first())
    if not m:
        raise HTTPException(status_code=404, detail="No group for this ride yet")
    g = db.get(models.RideGroup, m.group_id)
    maybe_assign_driver(db, g)
    return group_view(db, g, request_id)


# =====================  GROUPS  =====================

@app.post("/groups/{group_id}/respond")
def respond_to_invite(group_id: int, body: schemas.RespondBody, db: Session = Depends(get_db)):
    resolve_pending(db)
    g = db.get(models.RideGroup, group_id)
    if not g or g.status != "pending":
        raise HTTPException(status_code=400, detail="This invitation is no longer active.")
    m = get_member(db, group_id, body.request_id)
    if not m or m.status != "invited":
        raise HTTPException(status_code=400, detail="No invitation found.")
    now = now_ist()
    m.responded_at = now
    if body.accept:
        m.status = "accepted"
    else:
        m.status = "declined"
        r = db.get(models.RideRequest, m.request_id)
        if r:
            reopen(r, now)
    db.flush()
    finalize_group(db, g)
    return {"ok": True}


@app.post("/groups/{group_id}/cancel-invites")
def cancel_invites(group_id: int, body: schemas.RequestRef, db: Session = Depends(get_db)):
    g = db.get(models.RideGroup, group_id)
    m = get_member(db, group_id, body.request_id) if g else None
    if not g or not m or m.status != "organizer":
        raise HTTPException(status_code=404, detail="Group not found")
    if g.status != "pending":
        raise HTTPException(status_code=400, detail="These invitations are already settled.")
    g.status = "cancelled"
    now = now_ist()
    for o in members_of(db, g.id):
        r = db.get(models.RideRequest, o.request_id)
        if r and r.status in ("organizing", "invited"):
            reopen(r, now)
    db.commit()
    return {"ok": True}


@app.post("/groups/{group_id}/complete")
def complete_ride(group_id: int, body: schemas.RequestRef, db: Session = Depends(get_db)):
    g = db.get(models.RideGroup, group_id)
    m = get_member(db, group_id, body.request_id) if g else None
    if not g or not m or m.status not in JOINED:
        raise HTTPException(status_code=404, detail="Ride not found")
    if g.status == "completed":
        return {"ok": True}
    if g.status != "assigned":
        raise HTTPException(status_code=400, detail="Your driver has not been assigned yet.")
    g.status = "completed"
    g.completed_at = now_ist()
    db.commit()
    return {"ok": True}


@app.post("/groups/{group_id}/ratings")
def rate_ride(group_id: int, body: schemas.RatingCreate, db: Session = Depends(get_db)):
    g = db.get(models.RideGroup, group_id)
    me = get_member(db, group_id, body.request_id) if g else None
    if not g or not me or me.status not in JOINED:
        raise HTTPException(status_code=404, detail="Ride not found")
    if g.status != "completed":
        raise HTTPException(status_code=400, detail="You can rate a ride after it is completed.")
    if db.query(models.Rating).filter(models.Rating.group_id == g.id, models.Rating.rater_user_id == me.user_id).first():
        raise HTTPException(status_code=400, detail="You have already rated this ride.")
    now = now_ist()
    touched = []
    if body.driver_stars and g.driver_id:
        db.add(models.Rating(group_id=g.id, rater_user_id=me.user_id, target_type="driver",
                             target_id=g.driver_id, stars=body.driver_stars, created_at=now))
        touched.append(("driver", g.driver_id))
    for item in body.members:
        tm = db.get(models.GroupMember, item.member_id)
        if not tm or tm.group_id != g.id or tm.user_id == me.user_id or tm.status not in JOINED:
            continue
        db.add(models.Rating(group_id=g.id, rater_user_id=me.user_id, target_type="user",
                             target_id=tm.user_id, stars=item.stars, created_at=now))
        touched.append(("user", tm.user_id))
    db.flush()
    for kind, tid in touched:
        recompute_rating(db, kind, tid)
    db.commit()
    return {"ok": True}


@app.post("/groups/{group_id}/share", response_model=schemas.ShareOut)
def share_trip(group_id: int, body: schemas.RequestRef, db: Session = Depends(get_db)):
    m = get_member(db, group_id, body.request_id)
    if not m or m.status not in JOINED:
        raise HTTPException(status_code=404, detail="Ride not found")
    if not m.share_token:
        m.share_token = secrets.token_urlsafe(16)
        db.commit()
    return schemas.ShareOut(token=m.share_token)


@app.get("/api/trip/{token}", response_model=schemas.TripOut)
def trip_by_token(token: str, db: Session = Depends(get_db)):
    m = db.query(models.GroupMember).filter(models.GroupMember.share_token == token).first()
    if not m:
        raise HTTPException(status_code=404, detail="This trip link is not valid.")
    g = db.get(models.RideGroup, m.group_id)
    if g.status == "completed" and g.completed_at and now_ist() - g.completed_at > timedelta(hours=TRIP_LINK_HOURS):
        raise HTTPException(status_code=404, detail="This trip link has expired.")
    maybe_assign_driver(db, g)
    r = db.get(models.RideRequest, m.request_id)
    u = db.get(models.User, m.user_id)
    others = []
    for o in members_of(db, g.id):
        if o.id != m.id and o.status in JOINED:
            others.append(db.get(models.User, o.user_id).name.split()[0])
    d = db.get(models.Driver, g.driver_id) if g.driver_id else None
    return schemas.TripOut(
        status=g.status, rider_name=u.name.split()[0], others=others,
        pickup_label=r.pickup_label or "", drop_label=r.drop_label or "",
        driver_name=d.name if d else None, car_model=d.car_model if d else None,
        car_number=d.car_number if d else None, is_sample=bool(d.is_sample) if d else False)


# =====================  SAFETY  =====================

@app.post("/safety/report")
def report_rider(data: schemas.ReportCreate, db: Session = Depends(get_db)):
    reporter = db.get(models.User, data.reporter_id)
    if not reporter:
        raise HTTPException(status_code=404, detail="User not found")
    reported_id = None
    if data.reported_request_id:
        r = db.get(models.RideRequest, data.reported_request_id)
        reported_id = r.user_id if r else None
    elif data.reported_member_id:
        m = db.get(models.GroupMember, data.reported_member_id)
        reported_id = m.user_id if m else None
    if not reported_id:
        raise HTTPException(status_code=404, detail="Rider not found")
    if reported_id == reporter.id:
        raise HTTPException(status_code=400, detail="You cannot report yourself.")
    now = now_ist()
    db.add(models.Report(reporter_id=reporter.id, reported_id=reported_id, reason=data.reason,
                         details=data.details, created_at=now))
    if data.block and not blocked_pair(db, reporter.id, reported_id):
        db.add(models.Block(blocker_id=reporter.id, blocked_id=reported_id, created_at=now))
    db.commit()
    return {"ok": True, "blocked": data.block}


# =====================  DRIVERS  =====================

def hash_pin(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 100_000).hex()


def current_driver(x_driver_token: str = Header(default=""), db: Session = Depends(get_db)):
    d = None
    if x_driver_token:
        d = db.query(models.Driver).filter(
            models.Driver.token == x_driver_token, models.Driver.is_sample == False).first()  # noqa: E712
    if not d:
        raise HTTPException(status_code=401, detail="Please log in again.")
    d.last_seen = now_ist()
    db.commit()
    return d


def driver_ride_out(db: Session, g, waiting: int = 0):
    ms = [m for m in members_of(db, g.id) if m.status in JOINED]
    riders = []
    for m in ms:
        u = db.get(models.User, m.user_id)
        r = db.get(models.RideRequest, m.request_id)
        riders.append(schemas.RiderStop(name=u.name, pickup_label=r.pickup_label or "", drop_label=r.drop_label or ""))
    n = max(len(ms), 1)
    return schemas.DriverRideOut(group_id=g.id, status=g.status, total_fare=g.total_fare, rider_count=n,
                                 fare_per_rider=round(g.total_fare / n, 2), seconds_waiting=waiting, riders=riders)


@app.post("/driver/register", response_model=schemas.DriverSession)
def driver_register(data: schemas.DriverRegister, db: Session = Depends(get_db)):
    if db.query(models.Driver).filter(models.Driver.phone == data.phone).first():
        raise HTTPException(status_code=400, detail="This phone number is already registered. Please log in.")
    salt = secrets.token_hex(8)
    d = models.Driver(name=data.name.strip(), phone=data.phone, car_model=data.car_model.strip(),
                      car_number=data.car_number.strip().upper(), experience_years=data.experience_years,
                      is_sample=False, is_online=False, last_seen=now_ist(),
                      token=secrets.token_urlsafe(24), pin_salt=salt, pin_hash=hash_pin(data.pin, salt))
    db.add(d)
    db.commit()
    db.refresh(d)
    return schemas.DriverSession(driver=schemas.DriverMe.model_validate(d), token=d.token)


@app.post("/driver/login", response_model=schemas.DriverSession)
def driver_login(data: schemas.DriverLogin, db: Session = Depends(get_db)):
    d = db.query(models.Driver).filter(models.Driver.phone == data.phone, models.Driver.is_sample == False).first()  # noqa: E712
    if not d or not d.pin_salt or not secrets.compare_digest(hash_pin(data.pin, d.pin_salt), d.pin_hash or ""):
        raise HTTPException(status_code=401, detail="Wrong phone number or PIN.")
    d.token = secrets.token_urlsafe(24)
    d.last_seen = now_ist()
    db.commit()
    return schemas.DriverSession(driver=schemas.DriverMe.model_validate(d), token=d.token)


@app.get("/driver/me", response_model=schemas.DriverMe)
def driver_me(d=Depends(current_driver)):
    return d


@app.post("/driver/online", response_model=schemas.DriverMe)
def driver_online(body: schemas.OnlineBody, d=Depends(current_driver), db: Session = Depends(get_db)):
    d.is_online = body.online
    db.commit()
    return d


@app.get("/driver/offers", response_model=list[schemas.DriverRideOut])
def driver_offers(d=Depends(current_driver), db: Session = Depends(get_db)):
    resolve_pending(db)
    if not d.is_online:
        return []
    now = now_ist()
    groups = (db.query(models.RideGroup)
              .filter(models.RideGroup.status == "confirmed", models.RideGroup.driver_id == None,  # noqa: E711
                      models.RideGroup.confirmed_at >= now - timedelta(minutes=30))
              .order_by(models.RideGroup.id).all())
    return [driver_ride_out(db, g, int((now - g.confirmed_at).total_seconds())) for g in groups]


@app.post("/driver/rides/{group_id}/accept", response_model=schemas.DriverRideOut)
def driver_accept(group_id: int, d=Depends(current_driver), db: Session = Depends(get_db)):
    if not d.is_online:
        raise HTTPException(status_code=400, detail="Go online to accept rides.")
    busy = db.query(models.RideGroup).filter(models.RideGroup.driver_id == d.id, models.RideGroup.status == "assigned").first()
    if busy:
        raise HTTPException(status_code=400, detail="Please finish your current ride first.")
    g = db.get(models.RideGroup, group_id)
    if not g or g.status != "confirmed" or g.driver_id:
        raise HTTPException(status_code=409, detail="Another driver already took this ride.")
    g.driver_id = d.id
    g.driver_assigned_at = now_ist()
    g.status = "assigned"
    db.commit()
    return driver_ride_out(db, g)


@app.get("/driver/current", response_model=Optional[schemas.DriverRideOut])
def driver_current(d=Depends(current_driver), db: Session = Depends(get_db)):
    g = (db.query(models.RideGroup).filter(models.RideGroup.driver_id == d.id, models.RideGroup.status == "assigned")
         .order_by(models.RideGroup.id.desc()).first())
    return driver_ride_out(db, g) if g else None


@app.post("/driver/rides/{group_id}/complete")
def driver_complete(group_id: int, d=Depends(current_driver), db: Session = Depends(get_db)):
    g = db.get(models.RideGroup, group_id)
    if not g or g.driver_id != d.id:
        raise HTTPException(status_code=404, detail="Ride not found")
    if g.status == "assigned":
        g.status = "completed"
        g.completed_at = now_ist()
        db.commit()
    return {"ok": True}


# ---------- Web pages (keep these at the bottom) ----------

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/driver", include_in_schema=False)
def driver_page():
    return FileResponse(BASE_DIR / "static" / "driver.html")


@app.get("/trip/{token}", include_in_schema=False)
def trip_page(token: str):
    return FileResponse(BASE_DIR / "static" / "trip.html")