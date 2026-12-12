from fastapi import APIRouter, HTTPException

from corpusly.dependencies import AuthRepo, CurrentUser
from corpusly.errors import EmailTaken
from corpusly.schemas.auth import (
    LoginData,
    LoginResponse,
    SignUpData,
    SignUpResponse,
    UserSchema,
)
from corpusly.security.passwords import hash_password, verify_password
from corpusly.security.tokens import create_access_token

router = APIRouter(prefix="/auth", tags=["auth"])

INVALID_CREDENTIALS = "invalid email or password"
DUMMY_HASH = hash_password('dummy_hash_check_1')

@router.post('/signup')
def signup(signup_data: SignUpData, auth: AuthRepo) -> SignUpResponse:
    try:
        created_user = auth.create_user(signup_data.email, signup_data.password)
    except EmailTaken as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return SignUpResponse(user=created_user.to_public())


@router.post('/login')
def login(login_data: LoginData, auth: AuthRepo) -> LoginResponse:
    existing_user = auth.fetch_user_from_email(login_data.email)
    hash_to_check = existing_user.hashed_password if existing_user else DUMMY_HASH
    is_password_verified = verify_password(hash_to_check, login_data.password)
    if existing_user is None or not is_password_verified:
        raise HTTPException(status_code=401, detail=INVALID_CREDENTIALS)
    return LoginResponse(token_type='bearer', access_token=create_access_token(user_id=existing_user.user_id))


@router.get('/me')
def me(current_user: CurrentUser) -> UserSchema:
    return current_user.to_public()
