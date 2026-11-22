from pydantic import BaseModel, Field, field_validator


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_]+$")
    email: str = Field(min_length=3, max_length=254)
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=10, max_length=256)

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        value = value.strip().lower()
        if value.count("@") != 1 or "." not in value.rsplit("@", 1)[-1]:
            raise ValueError("Invalid email")
        return value


class LoginIn(BaseModel):
    login: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class ConversationIn(BaseModel):
    title: str = Field(default="", max_length=120)
    type: str = Field(pattern="^(direct|group)$")
    usernames: list[str] = Field(default_factory=list, max_length=99)


class ConversationUpdateIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    expected_version: int = Field(ge=1)


class MessageIn(BaseModel):
    content: str = Field(default="", max_length=2048)


class AttachmentInitIn(BaseModel):
    file_name: str = Field(min_length=1, max_length=255)
    mime_type: str = Field(default="application/octet-stream", max_length=127, pattern=r"^[\w.+-]+/[\w.+-]+$")
    size_byte: int = Field(gt=0, le=10 * 1024 * 1024)
