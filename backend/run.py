"""Docker 后端入口。仅使用 TCP 对端校验初始化请求的来源。"""

import logging

import uvicorn

from config import HOST, PORT

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    uvicorn.run("app:app", host=HOST, port=PORT, proxy_headers=False)
