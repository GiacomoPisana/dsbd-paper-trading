"""The contract of the API: what crosses it, apart from the table that stores it."""

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field


class RegisterIn(BaseModel):
    email: EmailStr
    # NIST SP 800-63B: length matters more than composition rules; a maximum bounds the hashing cost.
    password: str = Field(min_length=12, max_length=128)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    status: str
    created_at: datetime


class InternalUserOut(BaseModel):
    """What another service of the platform needs to know about a user."""

    id: uuid.UUID
    email: str
    status: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
