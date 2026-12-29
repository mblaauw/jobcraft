"""Parse multipart input on the loop, run database-backed endpoints in FastAPI's pool."""

from typing import Annotated

from fastapi import Depends, Request
from starlette.datastructures import FormData


async def _read(request: Request) -> FormData:
    return await request.form()


SubmittedForm = Annotated[FormData, Depends(_read)]
