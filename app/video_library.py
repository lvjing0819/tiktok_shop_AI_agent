"""Read-only, machine-local catalog. Never expose the drive as a static mount."""
import json
import os
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

DEFAULT_ROOT = "/Volumes/Elements/AI-video-agent-material/shapewear-video-database"


def catalog():
    root = Path(os.getenv("VIDEO_LIBRARY_ROOT") or DEFAULT_ROOT).resolve()
    try:
        index = root / "素材索引.json"
        if index.is_symlink():
            raise ValueError
        data = json.loads(index.read_text(encoding="utf-8"))
        if not isinstance(data["items"], list):
            raise ValueError
        for item in data["items"]:
            path = Path(item["path"])
            if path.is_absolute() or ".." in path.parts or path.suffix.lower() not in {".mp4", ".jpg"}:
                raise ValueError
        return root, data
    except (OSError, ValueError, TypeError, KeyError):
        raise HTTPException(503, "请连接 Elements 并检查素材索引。") from None


def router(scope):
    def local(request: Request, shop=Depends(scope)):
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"} or shop != "default":
            raise HTTPException(403, "素材库仅供本机默认工作区使用。")

    routes = APIRouter(prefix="/api/video-library", dependencies=[Depends(local)])

    @routes.get("")
    def index():
        return catalog()[1]

    @routes.get("/ai/index")
    def ai_index():
        from .creblock_media import records
        return {"items": records()}

    @routes.get("/ai/media/{uid}")
    def ai_media(uid: str):
        from .creblock_media import records, resolve
        row = next((r for r in records() if r["uid"] == uid), None)
        path = resolve(row) if row else None
        if not path:
            raise HTTPException(404, "AI 素材离线")
        return FileResponse(path, headers={"Cache-Control": "private, no-store"})

    @routes.get("/{number}")
    def media(number: int):
        root, data = catalog()
        if not 0 <= number < len(data["items"]):
            raise HTTPException(404)
        path = (root / data["items"][number]["path"]).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.suffix.lower() not in {".mp4", ".jpg"}:
            raise HTTPException(404, "文件不存在或硬盘已断开。")
        return FileResponse(path, headers={"Cache-Control": "private, no-store"})

    return routes
