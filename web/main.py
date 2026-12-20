"""網頁版進入點（在瀏覽器的 stlite 裡執行；stlite 支援最外層 await）。"""

import sys

if "src" not in sys.path:
    sys.path.insert(0, "src")

from tj import web_app

await web_app.main()  # noqa: F704, PLE1142
