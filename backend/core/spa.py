"""同源托管 React 构建产物的 SPA 静态文件服务。"""

from __future__ import annotations

from pathlib import PurePosixPath

from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles


class SPAStaticFiles(StaticFiles):
    """找不到页面路由时返回 index.html；API 与缺失静态资源仍保持 404。"""

    async def get_response(self, path: str, scope):
        request_path = scope.get("path", "")
        if request_path == "/api" or request_path.startswith("/api/"):
            raise HTTPException(status_code=404)
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            name = PurePosixPath(path).name
            if exc.status_code != 404 or "." in name:
                raise
            return await super().get_response("index.html", scope)
