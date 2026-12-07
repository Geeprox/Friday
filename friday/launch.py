"""启动只监听本机的家庭规划界面。"""

import os

import uvicorn


def main():
    uvicorn.run(
        "friday.app:app", host="127.0.0.1", port=int(os.environ.get("FRIDAY_PORT", "8730")), access_log=False
    )


if __name__ == "__main__":
    main()
