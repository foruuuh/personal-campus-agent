"""初始化或升级校园助手的本地数据库。"""

import argparse

from app.db.database import database_path, open_database


def main():
    parser = argparse.ArgumentParser(description="管理校园助手本地数据库")
    parser.add_argument("action", choices=["init"], help="初始化或升级数据库")
    parser.parse_args()
    with open_database():
        print(f"个人数据库已就绪，路径为 {database_path()}")


if __name__ == "__main__":
    main()
