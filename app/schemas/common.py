"""Shared schema building blocks."""

from pydantic import BaseModel, ConfigDict


class APIModel(BaseModel):
    """Base for response models: reads ORM attributes, forbids unknown fields on input."""

    model_config = ConfigDict(from_attributes=True, extra="forbid", str_strip_whitespace=True)


class MessageResponse(APIModel):
    message: str
