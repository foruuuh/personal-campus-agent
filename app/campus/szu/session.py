"""只持久化当前业务站点会话，不保存统一认证、支付站点、父域或本地存储。"""

from time import time
from urllib.parse import urlsplit

from app.campus.identity import SessionExpired

_KEYS = ("name", "value", "path", "httpOnly", "sameSite", "expires")


def site_cookies(cookies, url):
    origin = urlsplit(url)
    if origin.scheme != "https" or not origin.hostname:
        return ()
    result = []
    now = time()
    for item in cookies:
        domain = item.get("domain")
        path = item.get("path")
        expires = item.get("expires", -1)
        if (
            not isinstance(domain, str)
            or domain.removeprefix(".") != origin.hostname
            or not isinstance(path, str)
            or not path.startswith("/")
            or not (origin.path == path or origin.path.startswith(path.rstrip("/") + "/"))
            or not isinstance(item.get("name"), str)
            or not item["name"]
            or not isinstance(item.get("value"), str)
            or not isinstance(expires, (int, float))
            or (expires != -1 and expires <= now)
            or item.get("partitionKey")
        ):
            continue
        cookie = {k: item[k] for k in _KEYS if k in item}
        cookie.update(domain=origin.hostname, secure=True)
        result.append(cookie)
    return tuple(result)


def restore_cookies(context, url, session):
    cookies = site_cookies(session.cookies, url)
    if not cookies:
        raise SessionExpired("校园会话已过期，请手动登录。")
    context.add_cookies(list(cookies))
