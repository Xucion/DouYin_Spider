from enum import Enum

from utils.dy_util import generate_ree_key


class HeaderType(Enum):
    DOC = 'DOC'
    POST = 'POST'
    FORM = 'FORM'
    GET = 'GET'
    PROTOBUF = 'PROTOBUF'


class Header:
    def __init__(self):
        self.headers = {}

    def with_uifid(self, auth):
        """`uifid` 头，取自 UIFID Cookie。

        2026-08-16 抓包：主站绝大多数 aweme XHR 都把 uifid 既放 query 也放请求头，
        以前只有个别接口手工设过，其余全漏了。
        """
        uifid = (auth.cookie or {}).get('UIFID', '') if auth else ''
        if uifid:
            self.set_header('uifid', uifid)
        return self

    def with_bd_readonly(self, auth):
        """只读接口的 bd-ticket-guard 头（4 个，**不含 client-data**）。

        2026-08-16 实录（`comment/list` / `aweme/favorite` / `user/following/list`）
        headers_wire 里只有这四个：
            bd-ticket-guard-ree-public-key / -version: 2 /
            -web-sign-type / -web-version: 2
        """
        from utils.bd_ticket import ticket_guard_version
        try:
            if not getattr(auth, 'private_key', None):
                return self
            self.set_header('bd-ticket-guard-ree-public-key',
                            generate_ree_key(auth.private_key))
            self.set_header('bd-ticket-guard-version', '2')
            self.set_header('bd-ticket-guard-web-version',
                            str(ticket_guard_version(getattr(auth, 'ts_sign', '') or '')))
            algo = 'hmac' if str(getattr(auth, 'client_cert', '') or '').startswith('pub.') else 'ecdsa'
            self.set_header('bd-ticket-guard-web-sign-type', '1' if algo == 'hmac' else '0')
        except Exception:
            pass
        return self

    def set_header(self, key, value):
        self.headers[key] = value
        return self

    def set_referer(self, url):
        self.set_header('referer', url)
        return self

    def remove_header(self, key):
        if key in self.headers:
            del self.headers[key]
        return self

    def get(self):
        return self.headers

    def __call__(self):
        return self.headers


class HeaderBuilder:
    from utils.fingerprint import get_profile
    ua = get_profile()["ua"]
    sec_ch_ua = get_profile()["sec_ch_ua"]
    sec_ch_ua_platform = get_profile()["sec_ch_ua_platform"]
    accept_language = get_profile()["accept_language"]

    @staticmethod
    def build(header_type):
        """XHR 请求头，对齐浏览器实录。

        `sec-ch-ua` / `-mobile` / `-platform` **必须发**：这三个一度被删掉，
        依据是 CDP `Network.requestWillBeSent` 里看不到它们 —— 但那个事件只给
        页面 JS 设的头，浏览器网络层后加的要看 `requestWillBeSentExtraInfo`。
        补上 extraInfo 重抓后确认，主站 aweme XHR 是**带**这三个的。
        同理 `accept-language` / `priority` / `sec-fetch-*` 也确实要发。

        不发的是 `cache-control` / `pragma`（实录里确实没有）。
        `accept-encoding` / `cookie` / `content-length` 由 HTTP 层自己补。
        """
        header = Header()
        header.set_header('user-agent', HeaderBuilder.ua)
        if header_type == HeaderType.POST:
            header.set_header('accept', '*/*')
            header.set_header('content-type', 'application/json; charset=UTF-8')
        elif header_type == HeaderType.FORM:
            header.set_header('accept', 'application/json, text/plain, */*')
            header.set_header('content-type', 'application/x-www-form-urlencoded; charset=UTF-8')
        elif header_type == HeaderType.PROTOBUF:
            header.set_header('accept', 'application/x-protobuf')
            header.set_header('content-type', 'application/x-protobuf')
        elif header_type == HeaderType.GET:
            header.set_header('accept', 'application/json, text/plain, */*')
        elif header_type == HeaderType.DOC:
            header = Header()
            h = {
                'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
                'accept-language': HeaderBuilder.accept_language,
                'cache-control': 'no-cache',
                'cookie': '',
                'pragma': 'no-cache',
                'priority': 'u=0, i',
                'sec-ch-ua': HeaderBuilder.sec_ch_ua,
                'sec-ch-ua-mobile': '?0',
                'sec-ch-ua-platform': HeaderBuilder.sec_ch_ua_platform,
                'sec-fetch-dest': 'document',
                'sec-fetch-mode': 'navigate',
                'sec-fetch-site': 'none',
                'sec-fetch-user': '?1',
                'upgrade-insecure-requests': '1',
                'user-agent': HeaderBuilder.ua
            }
            header.headers.update(h)
            return header
        # 非 DOC 的 XHR 统一补上这几个，顺序照浏览器
        header.set_header('sec-ch-ua', HeaderBuilder.sec_ch_ua)
        header.set_header('sec-ch-ua-mobile', '?0')
        header.set_header('sec-ch-ua-platform', HeaderBuilder.sec_ch_ua_platform)
        header.set_header('accept-language', HeaderBuilder.accept_language)
        header.set_header('priority', 'u=1, i')
        header.set_header('sec-fetch-dest', 'empty')
        header.set_header('sec-fetch-mode', 'cors')
        header.set_header('sec-fetch-site', 'same-origin')
        return header
