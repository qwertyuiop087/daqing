"""独立启动与机器人共用的网页管理后台。"""
import sys
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import database
import webapp
from config import settings


if __name__ == "__main__":
    if not webapp.ADMIN_PASSWORD:
        sys.exit("未配置 ADMIN_PASSWORD，管理后台拒绝启动。")
    database.init_db()
    web.run_app(webapp.build_app(), host="0.0.0.0", port=settings.PORT)
