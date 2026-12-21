"""用临时文件观察建表、提交、重连、修改和删除。"""

import argparse
from datetime import date, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from app.db.database import database_path, open_database
from app.db.models import User
from app.db.profiles import get_preferences, save_profile, set_preferences


def demo(path: Path) -> None:
    today = date(2026, 12, 15)
    tomorrow = today + timedelta(days=1)

    with open_database(path) as sessions:
        with sessions.begin() as session:
            save_profile(session, 1, "小明", "计算机", 2)
            set_preferences(session, 1, study_end=time(21), focus_minutes=45, break_minutes=10)
            set_preferences(session, 1, only_on=today, study_end=time(22))

    print("已提交并关闭临时数据库，现在重新打开。")
    with open_database(path) as sessions:
        with sessions.begin() as session:
            user = session.get(User, 1)
            print(
                user.name, user.major, f"{user.grade} 年级，共 {len(user.preferences)} 条偏好记录"
            )
            for day in (today, tomorrow):
                prefs = get_preferences(session, 1, day)
                print(
                    day,
                    f"学到 {prefs.study_end:%H:%M}，专注 {prefs.focus_minutes} 分钟，休息 {prefs.break_minutes} 分钟",
                )

            set_preferences(session, 1, study_end=time(20, 30))
            print(f"修改长期值后，明天学到 {get_preferences(session, 1, tomorrow).study_end:%H:%M}")

        with sessions.begin() as session:
            session.delete(session.get(User, 1))
        with sessions() as session:
            print("删除演示用户后还能找到用户吗？", session.get(User, 1) is not None)


def main():
    parser = argparse.ArgumentParser(description="管理校园助手本地数据库")
    parser.add_argument("action", choices=["demo", "init"])
    if parser.parse_args().action == "demo":
        with TemporaryDirectory() as folder:
            demo(Path(folder) / "demo.db")
        print("演示结束，临时数据库已清理。")
    else:
        with open_database():
            print(f"个人数据库已就绪，路径为 {database_path()}")


if __name__ == "__main__":
    main()
