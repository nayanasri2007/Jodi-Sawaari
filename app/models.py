from sqlalchemy import Column, Integer, String, Boolean, Float, DateTime, ForeignKey
from app.database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    name = Column(String)
    phone = Column(String, unique=True)
    gender = Column(String)        # "male" or "female"
    verified = Column(Boolean, default=False)
    rating = Column(Float, default=5.0)


class RideRequest(Base):
    __tablename__ = "ride_requests"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"))

    pickup_lat = Column(Float)
    pickup_lng = Column(Float)
    drop_lat = Column(Float)
    drop_lng = Column(Float)
    pickup_label = Column(String, default="")
    drop_label = Column(String, default="")

    depart_time = Column(DateTime)
    flexibility_minutes = Column(Integer, default=15)
    created_at = Column(DateTime)

    preference = Column(String, default="mixed")   # "women_only", "men_only", "mixed"
    # open, invited, organizing, matched, solo, cancelled, expired
    status = Column(String, default="open")


class RideGroup(Base):
    __tablename__ = "ride_groups"

    id = Column(Integer, primary_key=True)
    total_fare = Column(Float)
    # pending (waiting for invited riders), confirmed (finding driver), assigned, completed, cancelled
    status = Column(String, default="pending")
    organizer_request_id = Column(Integer)
    created_at = Column(DateTime)
    confirmed_at = Column(DateTime)
    driver_id = Column(Integer)
    driver_assigned_at = Column(DateTime)
    completed_at = Column(DateTime)


class GroupMember(Base):
    __tablename__ = "group_members"

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("ride_groups.id"))
    request_id = Column(Integer, ForeignKey("ride_requests.id"))
    user_id = Column(Integer, ForeignKey("users.id"))
    status = Column(String, default="accepted")    # organizer, invited, accepted, declined
    responded_at = Column(DateTime)
    share_token = Column(String)


class Driver(Base):
    __tablename__ = "drivers"

    id = Column(Integer, primary_key=True)
    name = Column(String)
    phone = Column(String, unique=True)
    car_model = Column(String)
    car_number = Column(String)
    experience_years = Column(Integer, default=0)
    rating = Column(Float, default=5.0)
    is_sample = Column(Boolean, default=False)
    is_online = Column(Boolean, default=False)
    last_seen = Column(DateTime)
    token = Column(String)
    pin_salt = Column(String)
    pin_hash = Column(String)


class Block(Base):
    __tablename__ = "blocks"

    id = Column(Integer, primary_key=True)
    blocker_id = Column(Integer, ForeignKey("users.id"))
    blocked_id = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime)


class Report(Base):
    __tablename__ = "reports"

    id = Column(Integer, primary_key=True)
    reporter_id = Column(Integer, ForeignKey("users.id"))
    reported_id = Column(Integer, ForeignKey("users.id"))
    reason = Column(String)
    details = Column(String)
    created_at = Column(DateTime)


class Rating(Base):
    __tablename__ = "ratings"

    id = Column(Integer, primary_key=True)
    group_id = Column(Integer, ForeignKey("ride_groups.id"))
    rater_user_id = Column(Integer, ForeignKey("users.id"))
    target_type = Column(String)      # "user" or "driver"
    target_id = Column(Integer)
    stars = Column(Integer)
    created_at = Column(DateTime)