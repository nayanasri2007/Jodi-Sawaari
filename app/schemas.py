from datetime import datetime
from typing import Literal, Optional
from pydantic import BaseModel, Field


class UserCreate(BaseModel):
    name: str
    phone: str
    gender: Literal["male", "female"]


class UserOut(BaseModel):
    id: int
    name: str
    phone: str
    gender: str
    verified: bool
    rating: float
    model_config = {"from_attributes": True}


class RideRequestCreate(BaseModel):
    user_id: int
    pickup_lat: float = Field(ge=-90, le=90)
    pickup_lng: float = Field(ge=-180, le=180)
    drop_lat: float = Field(ge=-90, le=90)
    drop_lng: float = Field(ge=-180, le=180)
    pickup_label: str = Field(default="", max_length=200)
    drop_label: str = Field(default="", max_length=200)
    depart_time: datetime
    flexibility_minutes: int = 15
    preference: Literal["women_only", "men_only", "mixed"] = "mixed"


class RideRequestOut(RideRequestCreate):
    id: int
    status: str
    wait_seconds_left: Optional[int] = None
    model_config = {"from_attributes": True}


class MatchOut(BaseModel):
    id: int
    rider_name: str
    rider_rating: float
    preference: str
    depart_time: datetime
    pickup_label: str = ""
    drop_label: str = ""


class InviteCreate(BaseModel):
    invitee_request_ids: list[int] = Field(min_length=1, max_length=3)
    total_fare: float = Field(gt=0, le=100000)


class SoloCreate(BaseModel):
    total_fare: float = Field(gt=0, le=100000)


class RequestRef(BaseModel):
    request_id: int


class RespondBody(BaseModel):
    request_id: int
    accept: bool


class DriverPublic(BaseModel):
    id: int
    name: str
    phone: str
    car_model: str
    car_number: str
    experience_years: int
    rating: float
    is_sample: bool
    model_config = {"from_attributes": True}


class MemberOut(BaseModel):
    member_id: int
    name: str
    rating: float
    status: str
    is_organizer: bool
    is_me: bool
    pickup_label: str = ""
    drop_label: str = ""


class GroupOut(BaseModel):
    id: int
    status: str
    total_fare: float
    rider_count: int
    potential_count: int
    fare_per_rider: float
    fare_if_all_join: float
    seconds_left: Optional[int] = None
    my_status: str
    is_organizer: bool
    organizer_name: str
    organizer_rating: float
    my_member_id: int
    members: list[MemberOut]
    driver: Optional[DriverPublic] = None
    rated: bool = False


class ReportCreate(BaseModel):
    reporter_id: int
    reported_request_id: Optional[int] = None
    reported_member_id: Optional[int] = None
    reason: Literal["unsafe_behavior", "harassment", "fake_profile", "no_show", "other"]
    details: str = Field(default="", max_length=300)
    block: bool = False


class RatingItem(BaseModel):
    member_id: int
    stars: int = Field(ge=1, le=5)


class RatingCreate(BaseModel):
    request_id: int
    driver_stars: Optional[int] = Field(default=None, ge=1, le=5)
    members: list[RatingItem] = []


class ShareOut(BaseModel):
    token: str


class TripOut(BaseModel):
    status: str
    rider_name: str
    others: list[str]
    pickup_label: str
    drop_label: str
    driver_name: Optional[str] = None
    car_model: Optional[str] = None
    car_number: Optional[str] = None
    is_sample: bool = False


class DriverRegister(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    phone: str = Field(pattern=r"^[0-9]{10}$")
    pin: str = Field(pattern=r"^[0-9]{4,6}$")
    car_model: str = Field(min_length=2, max_length=60)
    car_number: str = Field(min_length=4, max_length=20)
    experience_years: int = Field(ge=0, le=60)


class DriverLogin(BaseModel):
    phone: str
    pin: str


class DriverMe(DriverPublic):
    is_online: bool


class DriverSession(BaseModel):
    driver: DriverMe
    token: str


class OnlineBody(BaseModel):
    online: bool


class RiderStop(BaseModel):
    name: str
    pickup_label: str = ""
    drop_label: str = ""


class DriverRideOut(BaseModel):
    group_id: int
    status: str
    total_fare: float
    rider_count: int
    fare_per_rider: float
    seconds_waiting: int = 0
    riders: list[RiderStop]