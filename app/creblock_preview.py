"""Run the local CreBlock UI without starting shop automation workers."""
import asyncio
import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles

from . import creblock, video_library

root=Path(__file__).resolve().parents[1]
load_dotenv(root/'.env')


@asynccontextmanager
async def lifespan(app):
    task=asyncio.create_task(creblock.worker())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


def scope(x_shop_id:str=Header(default='default'),authorization:str=Header(default='')):
    token=os.getenv('APP_TOKEN','')
    if token and not hmac.compare_digest(authorization,'Bearer '+token):
        raise HTTPException(401,'请填写工作台访问令牌')
    return x_shop_id


app=FastAPI(lifespan=lifespan)
app.include_router(creblock.router(scope))
app.include_router(video_library.router(scope))
app.mount('/',StaticFiles(directory=root/'frontend/dist',html=True))
