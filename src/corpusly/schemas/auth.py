from datetime import datetime

from pydantic import BaseModel, EmailStr, Field


class SignUpData(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginData(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class UserSchema(BaseModel):
    """A user as the API shows it. Never carries the password hash."""

    user_id: str
    email: EmailStr
    created_at: datetime
    updated_at: datetime


class UserRecord(UserSchema):
    """A user as the repository returns it, with the hash login needs.
    Internal only: convert with to_public() before it goes into a response."""

    hashed_password: str

    def to_public(self) -> UserSchema:
        return UserSchema(**self.model_dump(exclude={"hashed_password"}))


class SignUpResponse(BaseModel):
    user: UserSchema


class LoginResponse(BaseModel):
    token_type: str
    access_token: str
