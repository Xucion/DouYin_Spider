import base64
import json
import os
import pathlib
import re
import time
from tempfile import NamedTemporaryFile

from loguru import logger

from builder.header import HeaderBuilder, HeaderType
from builder.params import Params
from utils import http_client as requests
from utils.fingerprint import get_profile
from utils.im_wire import (
    IMWireError,
    as_int,
    as_list,
    as_text,
    build_im_envelope,
    nested,
    parse_chat_message,
    parse_im_response,
    parse_proto,
    pb_int,
    pb_msg,
    pb_str,
)
from utils.private_images import IMAGE_MESSAGE_TYPE, export_private_images, image_directory
from utils.private_videos import VIDEO_MESSAGE_TYPE, export_private_videos, video_directory


def recent_history_path(output_path, days):
    """生成最近 N 天的独立文件名，保留会话短 ID 后缀。"""
    path = pathlib.Path(output_path)
    name, separator, short_id = path.stem.rpartition('__')
    if separator and short_id:
        return path.with_name(f'{name}__recent_{days}d__{short_id}{path.suffix}')
    return path.with_name(f'{path.stem}__recent_{days}d{path.suffix}')


def check_risk_response(resp):
    """抖音风控拒绝时返回 HTTP 200 + 空 body 或 HTML 挑战页，原因只在响应头里，
    这里翻译成可读异常。直接 `resp.json()` 只会得到毫无信息量的 JSONDecodeError。
    """
    text = (resp.text or "").lstrip()
    if text.startswith("{") or text.startswith("["):
        return
    bd = resp.headers.get("X-Vc-Bdturing-Parameters")
    if bd:
        subtype = ""
        try:
            info = json.loads(base64.b64decode(bd + "=" * (-len(bd) % 4)))
            subtype = info.get("subtype", "")
        except Exception:
            pass
        raise RuntimeError(
            f"触发人机验证（bdturing {subtype or '未知类型'}）。"
            f"需在浏览器完成验证、或更换 IP / 降低请求频率后重试。logid={resp.headers.get('X-Tt-Logid')}")
    pp = resp.headers.get("X-Tt-Verify-Passport-Decision")
    if pp:
        scene = ""
        try:
            scene = json.loads(pp)["event_params"]["verify_scene"]
        except Exception:
            pass
        raise RuntimeError(
            f"需要二次身份验证（scene={scene or '未知'}）。"
            f"多为缺少 x-tt-session-dtrait 或账号风控所致。logid={resp.headers.get('X-Tt-Logid')}")
    if not text:
        raise RuntimeError(
            f"接口返回空响应（HTTP {resp.status_code}），通常是签名参数不对或被风控拦截。"
            f"logid={resp.headers.get('X-Tt-Logid')}")
    if "__ac_nonce" in text or "_$jsvmprt" in text:
        raise RuntimeError(
            f"命中 acrawler 挑战页（HTTP {resp.status_code}）。需要 __ac_signature，"
            f"该签名尚未纯算实现。logid={resp.headers.get('X-Tt-Logid')}")
    raise RuntimeError(
        f"接口返回非 JSON（HTTP {resp.status_code}），前 120 字：{text[:120]!r}。"
        f"logid={resp.headers.get('X-Tt-Logid')}")


def parse_aweme_id(url: str):
    """从作品链接里取 aweme_id，并归一化成 /video/ 形式的 referer。

    支持 `/video/<id>`、`/note/<id>`（图文）与带 `modal_id=<id>` 的链接。
    """
    m = re.search(r'/(?:video|note|slides)/(\d+)', url) or re.search(r'modal_id=(\d+)', url)
    if not m:
        raise ValueError(f"无法从链接中解析 aweme_id: {url}")
    aweme_id = m.group(1)
    return aweme_id, f'https://www.douyin.com/video/{aweme_id}'


class DouyinAPI:
    """Privactx 抖音数据源：只保留读取接口。"""

    douyin_url = 'https://www.douyin.com'

    # 私信消息类型，供导入和实时监听共用。
    IM_TEXT = 7
    IM_BIG_EMOJI = 5
    IM_STORY_PICTURE = IMAGE_MESSAGE_TYPE
    IM_STORY_VIDEO = VIDEO_MESSAGE_TYPE
    IM_VOICE = 17
    IM_ENCRYPT_VOICE = 109
    IM_SHARE_AWEME = 8
    IM_SHARE_PHOTOS = 77
    IM_SHARE_WEB = 26
    IM_SHARE_USER = 25
    IM_FILE = 6
    IM_SHARE_LIVE = 21
    IM_SHARE_COMMENT = 105
    IM_DYNAMIC_CARD = 110
    IM_SHARE_ARTICLE = 168
    IM_READ_RECEIPT = 50001

    _HISTORY_TYPE_NAMES = {
        IM_BIG_EMOJI: '大表情',
        IM_FILE: '文件',
        IM_TEXT: '文本',
        IM_SHARE_AWEME: '视频分享',
        IM_VOICE: '语音',
        IM_SHARE_LIVE: '直播间分享',
        IM_SHARE_USER: '用户主页分享',
        IM_SHARE_WEB: '网页分享',
        IM_STORY_PICTURE: '图片',
        IM_STORY_VIDEO: '视频',
        IM_SHARE_PHOTOS: '图文分享',
        IM_SHARE_COMMENT: '评论分享',
        IM_ENCRYPT_VOICE: '加密语音',
        IM_DYNAMIC_CARD: '动态卡片',
        IM_SHARE_ARTICLE: '文章分享',
        IM_READ_RECEIPT: '已读通知',
    }
    _POST_TYPES = (IM_SHARE_AWEME, IM_SHARE_PHOTOS, IM_SHARE_ARTICLE)
    _WORK_LINK_TYPES = (IM_SHARE_AWEME, IM_SHARE_PHOTOS, IM_SHARE_COMMENT, IM_DYNAMIC_CARD)
    _HISTORY_PREVIEW_FIELDS = {
        IM_STORY_VIDEO: ('inline_sign', 'poster'),
        **dict.fromkeys(_POST_TYPES, ('content_thumb', 'cover_url', 'cover_url_v2', 'cover_width', 'cover_height')),
        IM_SHARE_COMMENT: ('content_thumb', 'cover_url'),
        IM_DYNAMIC_CARD: ('cover_url',),
        IM_SHARE_LIVE: ('room_owner_avatar', 'cover_url', 'bottom_card_icon'),
    }
    _IMAGE_PREVIEW_URLS = ('large_url_list', 'medium_url_list', 'thumb_url_list')
    _HISTORY_HEADER_FIELDS = (
        'conversation_id', 'conversation_type', 'server_message_id',
        'index_in_conversation', 'conversation_short_id',
        'message_type', 'message_type_name', 'aweme_url', 'local_image_url', 'local_video_url',
        'sender_uid', 'sender_sec_uid', 'sender_nickname', 'is_self', 'timestamp_ms',
    )

    @staticmethod
    def get_user_all_work_info(auth, user_url: str, **kwargs) -> list:
        """
        获取用户全部作品信息.
        :param auth: DouyinAuth object.
        :param user_url: 用户主页URL.
        :return: 全部作品信息.
        """
        max_cursor = "0"
        work_list = []
        while True:
            res_json = DouyinAPI.get_user_work_info(auth, user_url, max_cursor)
            if "aweme_list" not in res_json.keys():
                break
            works = res_json["aweme_list"]
            max_cursor = str(res_json["max_cursor"])
            work_list.extend(works)
            if res_json["has_more"] != 1:
                break
        return work_list

    @staticmethod
    def get_user_work_info(auth, user_url: str, max_cursor, **kwargs) -> dict:
        """
        获取用户作品信息.
        :param auth: DouyinAuth object.
        :param user_url:  用户主页URL.
        :param max_cursor:  上一次请求的max_cursor.
        :return:
        """
        api = f"/aweme/v1/web/aweme/post/"
        user_id = user_url.split("/")[-1].split("?")[0]
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(user_url)
        headers.with_uifid(auth)
        # 字段与顺序照 2026-08-16 抓包（46 项）。注意几处只能看抓包才知道的细节：
        #   - version_code 是 290100 / 29.1.0，**这个接口特有**，不是主站通用的 170400
        #   - whale_cut_token 是**空值字段**，浏览器确实发（`whale_cut_token=`）。
        #     早先误判成"浏览器不发"并删掉了，根因是 parse_qsl 默认 keep_blank_values=False
        #     会把空值字段整个丢掉，对账脚本因此看不见它 —— 比对 query 一定要开 keep_blank_values
        #   - verifyFp / fp 在 **a_bogus 之后**（aweme/detail 那边却在之前，逐接口不同）
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("sec_user_id", user_id)
        params.add_param("max_cursor", max_cursor)
        params.add_param("locate_query", 'false')
        params.add_param("need_time_list", '1' if max_cursor == '0' else '0')
        params.add_param("time_list_query", '0')
        params.add_param("whale_cut_token", '')
        params.add_param("cut_version", '1')
        params.add_param("count", '18')
        params.add_param("publish_video_strategy_type", '2')
        # 实录：自己主页发 0、他人主页发 1。写死 0 去爬别人的作品与浏览器不一致，
        # 这里按 sec_user_id 是否是登录者本人来取（拿不到自己的 sec_uid 就按他人算）。
        _own = getattr(auth, 'sec_uid', None) or getattr(auth, '_sec_uid', None)
        params.add_param("from_user_page", '0' if (_own and _own == user_id) else '1')
        params.add_param("update_version_code", '170400')
        params.add_param("pc_client_type", '1')
        params.add_param("pc_libra_divert", 'Windows')
        params.add_param("support_h265", '1')
        params.add_param("support_dash", '1')
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("version_code", '290100')
        params.add_param("version_name", '29.1.0')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("browser_online", 'true')
        params.add_param("engine_name", 'Blink')
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("os_name", 'Windows')
        params.add_param("os_version", '10')
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("platform", 'PC')
        params.add_param("downlink", '10')
        params.add_param("effective_type", '4g')
        params.add_param("round_trip_time", '0')
        params.with_web_id(auth, user_url)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.with_verify_fp(auth)
        # 这个接口在 secsdk 的 webSign 策略表里，末尾还要带 timestamp + 签名
        resp = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                            headers=headers.get(), cookies=auth.cookie)
        check_risk_response(resp)
        result = resp.json()
        if hasattr(auth, "main_read_verified"):
            auth.main_read_verified = True
        return result

    @staticmethod
    def get_work_info(auth, url: str) -> dict:
        """
        获取作品信息.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :return: JSON.
        """
        api = f"/aweme/v1/web/aweme/detail/"
        aweme_id, url = parse_aweme_id(url)
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(url)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("aweme_id", aweme_id)
        # 实录里 aweme_id 之后紧跟这两个，缺了会少字段（2026-08-16 抓包）
        params.add_param("request_source", "600")
        params.add_param("origin_type", "video_page")
        # 公共组用 with_platform()：字段/顺序与浏览器同源接口一致，
        # 手写那版缺 pc_libra_divert / support_* ，会触发风控。
        # 但 version_code 必须回到 190500/19.5.0 —— 实录里 aweme/detail 就是这个值
        # （2026-08-22 用 browser_capture.json 做值层面对账时发现：上一轮换
        #  with_platform() 时把它一起降成了通用的 170400，属于自己引入的回退）。
        # version_code 是**按接口**取值的，不是全站一个常量：实录 63 条里
        # 59 条是 170400，但 aweme/detail=190500、aweme/post=290100。
        params.with_platform(round_trip_time='50', version_code='190500',
                             version_name='19.5.0')
        params.with_web_id(auth, url)
        params.with_uifid(auth)
        # 这个接口的 verifyFp / fp 在 msToken **之前**（各接口位置不同，以抓包为准）
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # 这个接口在 secsdk 的 webSign 策略表里，末尾还要带 timestamp + 签名
        resp = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                            headers=headers.get(), cookies=auth.cookie)
        check_risk_response(resp)
        result = resp.json()
        if hasattr(auth, "main_read_verified"):
            auth.main_read_verified = True
        return result

    @staticmethod
    def get_work_out_comment(auth, url: str, cursor: str = '0', **kwargs) -> dict:
        """
        获取作品的全部一级评论.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :param cursor: 评论游标.
        :return: JSON.
        """
        api = f"/aweme/v1/web/comment/list/"
        aweme_id, url = parse_aweme_id(url)
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(url)
        headers.with_uifid(auth)
        # 浏览器在这个接口上**带 bd-ticket-guard 全套**（2026-08-16 实录 headers_wire 确认）
        headers.with_bd_readonly(auth)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("aweme_id", aweme_id)
        params.add_param("cursor", cursor)
        params.add_param("count", "5")
        params.add_param("item_type", "0")
        # whale_cut_token / rcFT 是**空值字段**，浏览器确实发（`whale_cut_token=&...&rcFT=`）。
        # 别再用 parse_qsl 的默认行为去判断"浏览器发没发"——它会静默丢掉空值字段。
        params.add_param("whale_cut_token", "")
        params.add_param("cut_version", "1")
        params.add_param("rcFT", "")
        # 公共组改用 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, url)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get())
        check_risk_response(resp)
        resp_json = resp.json()
        return resp_json

    @staticmethod
    def get_work_all_out_comment(auth, url: str, **kwargs) -> list:
        """
        获取作品全部一级评论.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :return:
        """
        cursor = "0"
        comment_list = []
        while True:
            res_json = DouyinAPI.get_work_out_comment(auth, url, cursor)
            comments = res_json["comments"]
            cursor = str(res_json["cursor"])
            if comments is None or len(comments) == 0:
                break
            comment_list.extend(comments)
            if res_json["has_more"] != 1:
                break
        return comment_list

    @staticmethod
    def get_work_inner_comment(auth, comment: dict, cursor: str, count: str = '3', **kwargs):
        """
        获取作品评论的二级评论.
        :param count: 要获取的二级评论数量.
        :param auth: DouyinAuth object.
        :param comment: 一级评论信息.
        :param cursor: 评论游标.
        :return:
        """
        api = f"/aweme/v1/web/comment/list/reply/"
        aweme_id = comment['aweme_id']
        comment_id = comment['cid']
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f'https://www.douyin.com/video/{aweme_id}'
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("item_id", aweme_id)
        params.add_param("comment_id", comment_id)
        params.add_param("cut_version", "1")
        params.add_param("cursor", cursor)
        params.add_param("count", count)
        params.add_param("item_type", "0")
        # 这个端点**严格校验 a_bogus**（少数几个之一），签名输入必须和浏览器逐字节一致：
        #   - 公共组用 with_platform()，老的手写参数组缺 pc_libra_divert/support_*
        #   - **不带 uifid**
        #   - verifyFp / fp 放在 a_bogus **之后**，不参与签名
        # 三者错一个就会被判 bdturing（2026-08-16 用浏览器实录逐项比对确认）
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get())
        check_risk_response(resp)
        resp_json = resp.json()
        return resp_json

    @staticmethod
    def get_work_all_inner_comment(auth, comment: dict, **kwargs) -> list:
        """
        获取作品评论的全部二级评论.
        :param auth: DouyinAuth object.
        :param comment: 一级评论信息.
        :return: 二级评论列表.
        """
        cursor = "0"
        count = '5'
        comment_list = []
        while True:
            res_json = DouyinAPI.get_work_inner_comment(auth, comment, cursor, count)
            comments = res_json["comments"]
            cursor = str(res_json["cursor"])
            if type(comments) is list and len(comments) > 0:
                comment_list.extend(comments)
            if res_json["has_more"] != 1:
                break
        return comment_list

    @staticmethod
    def get_work_all_comment(auth, url: str, **kwargs):
        """
        获取作品全部评论.
        :param auth: DouyinAuth object.
        :param url: 作品URL.
        :return: 全部评论列表.
        """
        out_comment_list = DouyinAPI.get_work_all_out_comment(auth, url)
        for comment in out_comment_list:
            comment['reply_comment'] = []
            if comment['reply_comment_total'] > 0:
                inner_comment_list = DouyinAPI.get_work_all_inner_comment(auth, comment)
                comment['reply_comment'] = inner_comment_list
        return out_comment_list

    @staticmethod
    def get_user_info(auth, user_url: str, **kwargs) -> dict:
        """
        获取用户信息.
        :param auth: DouyinAuth object.
        :param user_url: 用户主页URL.
        :return: 用户信息.
        """
        api = f"/aweme/v1/web/user/profile/other/"
        user_id = user_url.split("/")[-1].split("?")[0]
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.set_referer(user_url)
        headers.with_uifid(auth)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("publish_video_strategy_type", '2')
        params.add_param("source", 'channel_pc_web')
        params.add_param("sec_user_id", user_id)
        params.add_param("personal_center_strategy", '1')
        # 2026-08-16 用户真实 Chrome 实录：personal_center_strategy 之后还有这两个，以前全漏了
        params.add_param("profile_other_record_enable", '1')
        params.add_param("land_to", '1')
        # 公共组换 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash，
        # 且 round_trip_time 写死 100（实录是 0）
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, user_url)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # 实录里 verifyFp / fp 在 a_bogus **之后**
        params.with_verify_fp(auth)
        resp = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), cookies=auth.cookie,
                            params=params.get())
        check_risk_response(resp)
        return resp.json()

    @staticmethod
    def get_user_favorite(auth, sec_id: str, max_cursor: str = '0', num: str = '18', **kwargs):
        """
        读取用户喜欢页（具体返回范围取决于账号权限）。
        :param auth: DouyinAuth object.
        :param sec_id:  用户SECID.
        :param max_cursor:  翻页游标.
        :param num: 请求的作品数量.
        :return: JSON.
        """
        headers = HeaderBuilder.build(HeaderType.GET)
        refer = f"https://www.douyin.com/user/{sec_id}?showTab=like"
        headers.set_referer(refer)
        headers.with_uifid(auth)
        # 实录 headers_wire 里这个接口带 bd-ticket-guard 全套
        headers.with_bd_readonly(auth)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        # 以前这里写死了别人的 sec_user_id，收藏页取的根本不是入参那个用户
        params.add_param("sec_user_id", sec_id)
        params.add_param("max_cursor", max_cursor)
        params.add_param("min_cursor", '0')
        # whale_cut_token 是空值字段，浏览器确实发（`whale_cut_token=`）
        params.add_param("whale_cut_token", '')
        params.add_param("cut_version", '1')
        params.add_param("count", num)
        params.add_param("publish_video_strategy_type", '2')
        # 公共组换 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth=auth, url=refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        # 实录里这个接口 **不带 msToken**（a_bogus 之后直接是 timestamp）
        params.with_a_bogus()
        response = requests.get(
            params.signed_url('https://www.douyin.com/aweme/v1/web/aweme/favorite/', auth),
            headers=headers.get(), cookies=auth.cookie)
        check_risk_response(response)
        return response.json()

    @staticmethod
    def get_my_uid(auth, **kwargs) -> int:
        """
        获取自己的用户ID.
        :param auth: DouyinAuth object.
        :return: 用户ID.
        """
        url = 'https://www.douyin.com/aweme/v1/web/query/user/'
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = 'https://www.douyin.com/'
        headers.set_header('referer', refer)
        headers.with_uifid(auth)
        params = Params()
        params.add_param('publish_video_strategy_type', '2')
        params.with_platform()
        params.with_uifid(auth)
        params.with_web_id(auth, refer)
        params.add_param('verifyFp', auth.cookie['s_v_web_id'])
        params.add_param('fp', auth.cookie['s_v_web_id'])
        params.with_a_bogus()
        resp = requests.get(url, params=params.get(), headers=headers.get(), cookies=auth.cookie)
        check_risk_response(resp)
        resp_json = resp.json()
        return int(resp_json['user_uid'])

    @staticmethod
    def get_my_sec_uid(auth, **kwargs) -> str:
        """
        获取自己的SECID.

        主站 `/user/self` 已改成客户端渲染，HTML 里不再有 secUid（2026-08-16 复核），
        所以走创作者中心的 user/info 拿（同一套 cookie），HTML 仅作兜底。
        :param auth: DouyinAuth object.
        :return: SECID.
        """
        try:
            resp = requests.get(
                "https://creator.douyin.com/web/api/media/user/info/",
                headers={
                    "accept": "application/json, text/plain, */*",
                    "accept-language": HeaderBuilder.accept_language,
                    "referer": "https://creator.douyin.com/creator-micro/home",
                    "user-agent": HeaderBuilder.ua,
                },
                cookies=auth.cookie, timeout=20,
            )
            sec_uid = ((resp.json() or {}).get("user") or {}).get("sec_uid")
            if sec_uid:
                return sec_uid
        except Exception:
            pass

        headers = HeaderBuilder().build(HeaderType.GET)
        response = requests.get("https://www.douyin.com/user/self", headers=headers.get(),
                                cookies=auth.cookie, params={"from_tab_name": "main"})
        found = re.findall(r'\\"secUid\\":\\"(.*?)\\"', response.text)
        if not found:
            raise RuntimeError("未取到 sec_uid：创作者接口与主站 HTML 都没拿到，请检查登录态")
        return found[0]

    @staticmethod
    def get_collect_list(auth, **kwargs):
        """
        获取我的收藏夹列表
        :param auth: DouyinAuth object.
        :return: JSON.
        """
        api = "/aweme/v1/web/collects/list/"
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.with_uifid(auth)
        refer = "https://www.douyin.com/?recommend=1"
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", "webapp")
        params.add_param("aid", "6383")
        params.add_param("channel", "channel_pc_web")
        params.add_param("cursor", "0")
        params.add_param("count", "20")
        # 公共组换 with_platform()：手写那版缺 pc_libra_divert / support_h265 / support_dash，
        # 且 downlink 写死 5.95、round_trip_time 写死 200（实录是 10 / 0）
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                           headers=headers.get(),
                           cookies=auth.cookie)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_user_follower_list(auth, user_id: str, sec_id: str, max_time: str = None, count: str = '20', **kwargs):
        """
        获取用户的粉丝列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param max_time: 最大时间戳.
        :param count: 数量.
        :return:  JSON.
        """
        # 实录 curl：max_time 传**当前秒级时间戳**、source_type=1 才返回粉丝；
        # 传 max_time=0 时服务端走另一条分支，返回 followers=[]（total 也是 0）
        if not max_time or max_time == '0':
            max_time = str(int(time.time()))
        # 实录 curl：max_time 传当前秒级时间戳、source_type=1 才返回粉丝；
        # 传 0 服务端走另一分支返回空列表（status_code 仍是 0，别被骗）
        if not max_time or max_time == '0':
            max_time = str(int(time.time()))
        api = "/aweme/v1/web/user/follower/list/"
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.with_uifid(auth)
        refer = f"https://www.douyin.com/user/{sec_id}"
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("user_id", user_id)
        params.add_param("sec_user_id", sec_id)
        params.add_param("offset", '0')
        params.add_param("min_time", '0')
        params.add_param("max_time", max_time)
        params.add_param("count", count)
        params.add_param("source_type", '2' if max_time == '0' else '1')
        params.add_param("gps_access", '0')
        params.add_param("address_book_access", '0')
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        res = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                           cookies=auth.cookie)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_some_user_follower_list(auth, user_id: str, sec_id: str, num: int, **kwargs) -> list:
        """
        获取用户的前num个粉丝列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param num: 要获取的数量
        :return: 粉丝列表.
        """
        max_time = "0"
        count = "20"
        follower_list = []
        while True:
            res_json = DouyinAPI.get_user_follower_list(auth, user_id, sec_id, max_time, count)
            followers = res_json["followers"]
            follower_list.extend(followers)
            if res_json["has_more"] != 1 or len(follower_list) >= num:
                break
            max_time = res_json["min_time"]
        if len(follower_list) > num:
            follower_list = follower_list[:num]
        return follower_list

    @staticmethod
    def get_user_following_list(auth, user_id: str, sec_id: str, max_time: str = '0', count: str = '20', **kwargs):
        """
        获取用户的关注列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param max_time: 最大时间戳.
        :param count: 数量.
        :return:
        """
        api = "/aweme/v1/web/user/following/list/"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = f"https://www.douyin.com/user/{sec_id}"
        headers.set_referer(refer)
        # 实录 headers_wire 里带 bd-ticket-guard 全套
        headers.with_bd_readonly(auth)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("user_id", user_id)
        params.add_param("sec_user_id", sec_id)
        params.add_param("offset", '0')
        params.add_param("min_time", '0')
        params.add_param("max_time", max_time)
        params.add_param("count", count)
        params.add_param("source_type", '2' if max_time == '0' else '1')
        params.add_param("gps_access", '0')
        params.add_param("address_book_access", '0')
        params.add_param("is_top", '1')
        params.add_param("pc_client_type", '1')
        # 实录里这个接口特有两个 webcast 字段，位置在 pc_client_type 之后
        params.add_param("pc_libra_divert", 'Windows')
        params.add_param("support_h265", '1')
        params.add_param("support_dash", '1')
        params.add_param("webcast_sdk_version", '170400')
        params.add_param("webcast_version_code", '170400')
        params.add_param("version_code", '170400')
        params.add_param("version_name", '17.4.0')
        params.add_param("cookie_enabled", 'true')
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", 'zh-CN')
        params.add_param("browser_platform", 'Win32')
        params.add_param("browser_name", get_profile()["browser_name"])
        params.add_param("browser_version", get_profile()["browser_version"])
        params.add_param("browser_online", 'true')
        params.add_param("engine_name", 'Blink')
        params.add_param("engine_version", get_profile()["engine_version"])
        params.add_param("os_name", 'Windows')
        params.add_param("os_version", '10')
        params.add_param("cpu_core_num", get_profile()["cpu_core_num"])
        params.add_param("device_memory", get_profile()["device_memory"])
        params.add_param("platform", 'PC')
        params.add_param("downlink", '10')
        params.add_param("effective_type", '4g')
        params.add_param("round_trip_time", '0')
        params.with_web_id(auth, refer)
        params.with_verify_fp(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        # collects/list 在 secsdk webSign 策略表里，缺签名会被 ArgusSecurityPlugin 403
        res = requests.get(params.signed_url(f'{DouyinAPI.douyin_url}{api}', auth),
                           headers=headers.get(),
                           cookies=auth.cookie)
        check_risk_response(res)
        return res.json()

    @staticmethod
    def get_some_user_following_list(auth, user_id: str, sec_id: str, num: int, **kwargs) -> list:
        """
        获取用户的前num个关注列表
        :param auth: DouyinAuth object.
        :param user_id: 用户ID.
        :param sec_id: 用户sec_id.
        :param num: 要获取的数量
        :return: 关注列表.
        """
        max_time = "0"
        count = "20"
        following_list = []
        while True:
            res_json = DouyinAPI.get_user_following_list(auth, user_id, sec_id, max_time, count)
            followings = res_json["followings"]
            following_list.extend(followings)
            if res_json["has_more"] != 1 or len(following_list) >= num:
                break
            max_time = res_json["min_time"]
        if len(following_list) > num:
            following_list = following_list[:num]
        return following_list

    @staticmethod
    def get_notice_list(auth, min_time='0', max_time='0', count='10', notice_group='960', **kwargs):
        """
        获得通知
        :param auth: DouyinAuth object.
        :param min_time: 最小时间戳.
        :param max_time: 最大时间戳.
        :param count: 数量.
        :param notice_group: 消息类型 700 全部消息 401 粉丝 601 @我的 2 评论 3 点赞
        :return: JSON.
        """
        api = "/aweme/v1/web/notice/"
        headers = HeaderBuilder().build(HeaderType.GET)
        headers.with_uifid(auth)
        refer = "https://www.douyin.com/?recommend=1"
        headers.set_referer(refer)
        params = Params()
        params.add_param("device_platform", 'webapp')
        params.add_param("aid", '6383')
        params.add_param("channel", 'channel_pc_web')
        params.add_param("is_new_notice", '1')
        params.add_param("is_mark_read", '0')
        params.add_param("notice_group", notice_group)
        params.add_param("count", count)
        params.add_param("min_time", min_time)
        params.add_param("max_time", max_time)
        params.with_platform(round_trip_time='0')
        params.with_web_id(auth, refer)
        params.with_uifid(auth)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus()
        params.add_param("verifyFp", auth.cookie['s_v_web_id'])
        params.add_param("fp", auth.cookie['s_v_web_id'])
        res = requests.get(f'{DouyinAPI.douyin_url}{api}', headers=headers.get(), params=params.get(),
                           cookies=auth.cookie)
        check_risk_response(res)
        res_json = res.json()
        # 服务端把通知放在 notice_list_v2；旧的 notice_list 恒为 []。
        # 只看 status_code 会以为正常（sc=0），实际一条数据都没取到。
        # 这里回填一份到 notice_list，保证两个字段都能用。
        if not res_json.get("notice_list") and res_json.get("notice_list_v2"):
            res_json["notice_list"] = res_json["notice_list_v2"]
        return res_json

    @staticmethod
    def get_some_notice_list(auth, num: int = 20, notice_group='960', **kwargs) -> list:
        """
        获得前num条通知
        :param auth: DouyinAuth object.
        :param num: 数量.
        :param notice_group: 消息类型 | 700 全部消息 401 粉丝 601 @我的 2 评论 3 点赞
        :return:
        """
        min_time = "0"
        max_time = "0"
        count = "10"
        notice_list = []
        while True:
            res_json = DouyinAPI.get_notice_list(auth, min_time, max_time, count, notice_group)
            notices = res_json["notice_list_v2"]
            notice_list.extend(notices)
            if res_json["has_more"] != 1 or len(notice_list) >= num:
                break
            min_time = res_json["min_time"]
            max_time = res_json["max_time"]
        if len(notice_list) > num:
            notice_list = notice_list[:num]
        return notice_list

    @staticmethod
    def get_conversation_list(auth, to_user_id: int, conversation_short_id: int, **kwargs) -> dict | None:
        """按原接口查询一个已有单聊，不创建会话，也不返回会话凭证。"""
        data = (
            pb_str(1, f"0:1:{auth.get_uid()}:{to_user_id}")
            + pb_int(2, conversation_short_id)
            + pb_int(3, 1)
        )
        headers = HeaderBuilder.build(HeaderType.PROTOBUF)
        headers.set_referer('https://www.douyin.com/')
        response = requests.post(
            "https://imapi.douyin.com/v2/conversation/get_info_list",
            headers=headers.get(),
            cookies=auth.cookie,
            data=build_im_envelope(610, 0, pb_msg(1, data)),
            timeout=kwargs.get('timeout', 30),
        )
        response.raise_for_status()
        try:
            conversation = nested(parse_im_response(response.content, 610), 1)
        except IMWireError:
            return None
        if not conversation:
            return None
        metadata = nested(conversation, 50) or {}
        return {
            'conversation_id': as_text(conversation, 1),
            'conversation_short_id': as_int(conversation, 2),
            'owner_uid': as_int(metadata, 12),
            'owner_sec_uid': as_text(metadata, 13),
        }

    @staticmethod
    def _private_name_cache_path(cache_path=None) -> pathlib.Path:
        """返回私聊昵称缓存文件路径。"""
        if cache_path:
            return pathlib.Path(cache_path).expanduser()
        return pathlib.Path(__file__).resolve().parents[1] / 'datas' / 'private_user_names.json'

    @staticmethod
    def _load_private_name_cache(cache_path=None) -> dict[str, str]:
        """读取 sec_uid 到昵称的本地缓存。"""
        path = DouyinAPI._private_name_cache_path(cache_path)
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (FileNotFoundError, OSError, TypeError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(payload, dict):
            return {}
        return {
            str(sec_uid): str(nickname).strip()
            for sec_uid, nickname in payload.items()
            if sec_uid.strip() and isinstance(nickname, str) and nickname.strip()
        }

    @staticmethod
    def _save_private_name_cache(name_cache, cache_path=None):
        """原子写入 sec_uid 到昵称的本地缓存。"""
        path = DouyinAPI._private_name_cache_path(cache_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f'{path.name}.tmp')
            temporary.write_text(
                json.dumps(name_cache, ensure_ascii=False, indent=2) + '\n',
                encoding='utf-8',
            )
            temporary.replace(path)
        except OSError as exc:
            logger.debug('保存私聊昵称缓存失败：{}', exc)

    @staticmethod
    def get_im_user_info(auth, sec_uids, **kwargs) -> dict[str, dict]:
        """批量获取私信用户公开资料，只读返回 sec_uid 到资料的映射。"""
        unique_sec_uids = []
        seen = set()
        for sec_uid in sec_uids or []:
            sec_uid = str(sec_uid or '').strip()
            if sec_uid and sec_uid not in seen:
                seen.add(sec_uid)
                unique_sec_uids.append(sec_uid)
        if not unique_sec_uids:
            return {}

        url = "https://www.douyin.com/aweme/v1/web/im/user/info/"
        headers = HeaderBuilder().build(HeaderType.FORM)
        headers.set_referer('https://www.douyin.com/chat?isPopup=1')
        headers.set_header('origin', 'https://www.douyin.com')
        response = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data={'sec_user_ids': json.dumps(unique_sec_uids, ensure_ascii=False)},
            timeout=kwargs.get('timeout', 30),
        )
        if response.status_code != 200:
            raise RuntimeError(f'获取私信用户资料失败: HTTP {response.status_code}')
        check_risk_response(response)
        payload = response.json()
        if payload.get('status_code', 0):
            raise RuntimeError(
                f"获取私信用户资料失败: {payload.get('status_code')} {payload.get('status_msg', '')}".strip()
            )
        result = {}
        for user in payload.get('data') or []:
            if isinstance(user, dict) and user.get('sec_uid'):
                result[str(user['sec_uid'])] = user
        return result

    @staticmethod
    def _resolve_private_names(auth, sec_uids, *, name_cache_path=None, timeout=30):
        """私聊列表和历史导出共享昵称缓存；按批补齐缺失的用户。"""
        unique = dict.fromkeys(uid for uid in sec_uids if uid)
        if not unique:
            return {}
        names = DouyinAPI._load_private_name_cache(name_cache_path)
        missing = [uid for uid in unique if uid not in names]
        updated = False
        for start in range(0, len(missing), 50):
            batch = missing[start:start + 50]
            try:
                profiles = DouyinAPI.get_im_user_info(auth, batch, timeout=timeout)
            except Exception as exc:
                logger.debug('批量获取私信昵称失败：{}', type(exc).__name__)
                continue
            for uid in batch:
                nickname = str(profiles.get(uid, {}).get('nickname') or '').strip()
                if nickname:
                    names[uid] = nickname
                    updated = True
        if updated:
            DouyinAPI._save_private_name_cache(names, name_cache_path)
        return names

    @staticmethod
    def _private_own_uid(auth):
        try:
            uid = int(auth.get_uid() or 0)
        except Exception:
            return None
        return uid if uid > 0 else None

    @staticmethod
    def list_private_conversations(auth, **kwargs) -> list[dict]:
        """获取当前账号的私信会话列表，只读，不标记已读。"""
        url = "https://imapi.douyin.com/v1/message/get_message_by_init"
        request_body = pb_int(2, 0, always=True)
        payload = build_im_envelope(2043, 1, request_body)
        headers = HeaderBuilder().build(HeaderType.PROTOBUF)
        headers.set_header('referer', 'https://www.douyin.com/')
        headers.set_header('origin', 'https://www.douyin.com')
        response = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data=payload,
            timeout=kwargs.get('timeout', 60),
        )
        if response.status_code != 200:
            raise RuntimeError(f'获取私信会话列表失败: HTTP {response.status_code}')
        try:
            body = parse_im_response(response.content, 2043)
        except IMWireError as exc:
            raise RuntimeError(f'获取私信会话列表失败: {exc}') from exc

        conversations = []
        resolve_names = kwargs.get('resolve_names', True)
        own_uid = DouyinAPI._private_own_uid(auth)
        for raw_entry in as_list(body.get(1)):
            if not isinstance(raw_entry, bytes):
                continue
            try:
                entry = parse_proto(raw_entry)
            except IMWireError:
                continue
            core = nested(entry, 1)
            if core is None:
                continue
            conversation = {
                'conversation_id': as_text(core, 1),
                'conversation_short_id': as_int(core, 2),
                'conversation_type': as_int(core, 3),
                'name': as_text(core, 5),
                'owner_uid': 0,
                'owner_sec_uid': '',
                'peer_sec_uid': '',
                'nickname': '',
                'participants': [],
            }
            # 私聊的字段 6 是嵌套的参与者列表，不能直接按 UTF-8 文本读取。
            # 每个参与者对象的字段 1 是数字 uid，字段 5 是 sec_uid。
            participant_block = nested(core, 6)
            if participant_block is not None:
                for raw_participant in as_list(participant_block.get(1)):
                    if not isinstance(raw_participant, bytes):
                        continue
                    try:
                        participant = parse_proto(raw_participant)
                    except IMWireError:
                        continue
                    conversation['participants'].append({
                        'uid': as_int(participant, 1),
                        'sec_uid': as_text(participant, 5),
                    })
            metadata = nested(core, 50)
            if metadata is not None:
                conversation['name'] = (
                    as_text(metadata, 5)
                    or as_text(metadata, 6)
                    or conversation['name']
                )
                conversation['owner_uid'] = as_int(metadata, 12)
                conversation['owner_sec_uid'] = as_text(metadata, 13)
            if conversation['conversation_type'] == 1:
                # 单聊字段里通常没有直接可显示的昵称。先排除会话属主，
                # 再用对方 sec_uid 请求公开用户资料，读取 nickname。
                if own_uid:
                    # 私聊参与者中，uid 不等于当前账号 uid 的对象才是对方。
                    peer_candidates = [
                        participant['sec_uid']
                        for participant in conversation['participants']
                        if participant['uid'] != own_uid and participant['sec_uid']
                    ]
                else:
                    # 无法读取当前账号 uid 时，metadata 中的 owner_sec_uid 通常就是对方。
                    peer_candidates = [conversation['owner_sec_uid']] if conversation['owner_sec_uid'] else []
                    if not peer_candidates:
                        peer_candidates = [
                            participant['sec_uid']
                            for participant in conversation['participants']
                            if participant['sec_uid']
                        ]
                peer_sec_uid = peer_candidates[0] if peer_candidates else ''
                conversation['peer_sec_uid'] = peer_sec_uid
                # 名称稍后通过私信专用批量接口一次性补齐，避免逐个请求触发风控。
                conversation['nickname'] = ''
                name = conversation['name']
                if not name or '\ufffd' in name or '\x08' in name:
                    conversation['name'] = f'私聊用户 {peer_sec_uid}' if peer_sec_uid else '私聊用户'
            conversations.append(conversation)

        if resolve_names:
            peer_sec_uids = [
                conversation['peer_sec_uid']
                for conversation in conversations
                if conversation.get('conversation_type') == 1 and conversation.get('peer_sec_uid')
            ]
            name_cache = DouyinAPI._resolve_private_names(
                auth, peer_sec_uids, name_cache_path=kwargs.get('name_cache_path'),
                timeout=kwargs.get('timeout', 30),
            )
            for conversation in conversations:
                peer_sec_uid = conversation.get('peer_sec_uid', '')
                nickname = name_cache.get(peer_sec_uid, '')
                conversation['nickname'] = nickname
                if nickname:
                    conversation['name'] = nickname
        return conversations

    @staticmethod
    def get_private_history(
        auth,
        conversation_id: str,
        conversation_short_id: int,
        conversation_type: int = 1,
        cursor: int = 0,
        count: int = 50,
        **kwargs,
    ) -> tuple[list[dict], int]:
        """获取指定私信会话的一页历史消息，只读，不标记已读。"""
        count = max(1, min(int(count), 50))
        request_body = b''.join((
            pb_str(1, conversation_id),
            pb_int(2, conversation_type, always=True),
            pb_int(3, conversation_short_id, always=True),
            pb_int(4, 1, always=True),
            pb_int(5, cursor, always=True),
            pb_int(6, count, always=True),
        ))
        url = "https://imapi.douyin.com/v1/message/get_by_conversation"
        payload = build_im_envelope(301, 0, request_body)
        headers = HeaderBuilder().build(HeaderType.PROTOBUF)
        headers.set_header('referer', 'https://www.douyin.com/chat?isPopup=1')
        headers.set_header('origin', 'https://www.douyin.com')
        response = requests.post(
            url,
            headers=headers.get(),
            cookies=auth.cookie,
            data=payload,
            timeout=kwargs.get('timeout', 30),
        )
        if response.status_code != 200:
            raise RuntimeError(f'获取私信历史记录失败: HTTP {response.status_code}')
        try:
            body = parse_im_response(response.content, 301)
        except IMWireError as exc:
            raise RuntimeError(f'获取私信历史记录失败: {exc}') from exc
        messages = []
        for raw_message in as_list(body.get(1)):
            if isinstance(raw_message, bytes):
                try:
                    messages.append(parse_chat_message(raw_message))
                except IMWireError:
                    continue
        return messages, as_int(body, 2)

    @staticmethod
    def _dynamic_card_item_id(content):
        """动态卡片的作品 ID 可能位于 aweme_info 内。"""
        info = content.get('aweme_info')
        return content.get('item_id') or (info.get('item_id') if isinstance(info, dict) else None)

    @staticmethod
    def _is_template_or_empty_anchor(anchor):
        """仅识别已见的模板入口，其他锚点可能携带作品相关信息。"""
        if not isinstance(anchor, dict):
            return False
        return (
            not anchor
            or (anchor.get('type') == 1002 and anchor.get('title_tag') == '拍同款')
            or (anchor.get('type') == 1003 and bool(anchor.get('template_id')))
        )

    @classmethod
    def _history_message(cls, message):
        """只清理历史副本，保留单页查询和实时事件的原始内容。"""
        message = message.copy()
        # 解析器始终提供 content。若旧记录只有原始正文，原样保留，避免丢失。
        if 'content' in message:
            message.pop('content_raw', None)

        content = message.get('content')
        kind = message.get('message_type')
        if not isinstance(content, dict) or not isinstance(kind, int):
            return message
        if kind == cls.IM_STORY_PICTURE:
            picture = content.copy()
            picture.pop('inline_sign', None)
            resource = picture.get('resource_url')
            if isinstance(resource, dict):
                picture['resource_url'] = {k: v for k, v in resource.items() if k not in cls._IMAGE_PREVIEW_URLS}
            message['content'] = picture
            return message
        # 动态卡片也可能与作品无关，仅在识别出作品 ID 时去掉封面。
        if kind == cls.IM_DYNAMIC_CARD:
            item_id = cls._dynamic_card_item_id(content)
            if not re.fullmatch(r'[1-9][0-9]*', str(item_id).strip()):
                return message
        excluded = cls._HISTORY_PREVIEW_FIELDS.get(kind)
        if excluded:
            message['content'] = {k: v for k, v in content.items() if k not in excluded}
            if kind in cls._POST_TYPES and cls._is_template_or_empty_anchor(content.get('anchor_info')):
                del message['content']['anchor_info']
        return message

    @staticmethod
    def _private_message_key(conversation_id, message):
        """生成私信消息的稳定去重键。"""
        server_message_id = message.get('server_message_id')
        index_in_conversation = message.get('index_in_conversation')
        if server_message_id or index_in_conversation:
            return (
                'message',
                str(conversation_id),
                server_message_id,
                index_in_conversation,
            )
        # 本地补充的类型名称、链接和发送者信息不参与去重。
        local_fields = (
            'message_type_name', 'aweme_url', 'video_url',
            'local_image_url', 'local_video_url', 'sender_nickname', 'is_self',
        )
        original = {k: v for k, v in message.items() if k not in local_fields}
        return (
            'content',
            json.dumps(original, ensure_ascii=False, sort_keys=True, default=str),
        )

    @classmethod
    def _add_private_aweme_url(cls, message):
        """为视频、图文、评论和其他作品分享卡片补充作品页链接。"""
        content = message.get('content')
        message_type = message.get('message_type')
        if not isinstance(content, dict) or message_type not in cls._WORK_LINK_TYPES:
            return

        item_id = content.get('itemId')
        if message_type == cls.IM_DYNAMIC_CARD:
            item_id = cls._dynamic_card_item_id(content)
        item_id = str(item_id).strip()
        if not re.fullmatch(r'[1-9][0-9]*', item_id):
            return

        # 评论卡片的 media_type 指向原作品；类型不明时使用通用详情页。
        media_type = str(content.get('media_type')) if message_type == cls.IM_SHARE_COMMENT else None
        if message_type == cls.IM_SHARE_AWEME or media_type == '1':
            path = f'video/{item_id}'
        elif message_type == cls.IM_SHARE_PHOTOS or media_type == '2':
            path = f'note/{item_id}'
        else:
            path = f'discover?modal_id={item_id}'
        message['aweme_url'] = f'{cls.douyin_url}/{path}'

    @staticmethod
    def _format_history_message(message):
        """按固定顺序输出消息头，保留额外字段，将正文放在最后。"""
        kind = message.get('message_type')
        fields = message.copy()
        fields['message_type_name'] = DouyinAPI._HISTORY_TYPE_NAMES.get(kind) if isinstance(kind, int) else None
        if kind == DouyinAPI.IM_STORY_PICTURE:
            fields.setdefault('local_image_url', None)
        if kind == DouyinAPI.IM_STORY_VIDEO:
            fields.setdefault('local_video_url', None)
        ordered = {key: fields.pop(key) for key in DouyinAPI._HISTORY_HEADER_FIELDS if key in fields}
        if 'content' in fields:
            fields['content'] = fields.pop('content')
        ordered.update(fields)
        return ordered

    @staticmethod
    def _private_message_sort_key(message):
        """生成私信消息的时间排序键。"""
        return (
            message.get('timestamp_ms')
            if isinstance(message.get('timestamp_ms'), (int, float))
            else float('inf'),
            message.get('index_in_conversation')
            if isinstance(message.get('index_in_conversation'), (int, float))
            else float('inf'),
            message.get('server_message_id')
            if isinstance(message.get('server_message_id'), (int, float))
            else float('inf'),
        )

    @staticmethod
    def _load_private_history(output_path):
        """只有文件不存在时才从空历史开始，读取失败时禁止覆盖。"""
        try:
            with open(output_path, encoding='utf-8') as file:
                messages = json.load(file)
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise ValueError(f'无法读取累计历史，已停止导出，请检查文件 {output_path}') from exc
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError(f'累计历史必须是消息对象数组，已停止导出，请检查文件 {output_path}')
        return messages

    @staticmethod
    def _write_private_history(output_path, messages):
        """在目标目录写完临时文件后原子替换，失败时保留原文件。"""
        path = pathlib.Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
                temporary = pathlib.Path(file.name)
                json.dump(messages, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def export_private_history(
        auth,
        conversation_id: str,
        conversation_short_id: int,
        output_path: str,
        conversation_type: int = 1,
        max_pages: int = 20,
        count: int = 50,
        days: int | None = None,
        recent_output_path: str | None = None,
        *,
        download_images: bool = False,
        image_counts: dict | None = None,
        download_videos: bool = False,
        video_counts: dict | None = None,
        **kwargs,
    ) -> list[dict]:
        """增量导出指定会话历史消息，可分别启用所选时段的原图和原视频下载。"""
        if days is not None:
            days = int(days)
            if days < 1:
                raise ValueError('days 必须是大于等于 1 的整数')
            cutoff_ms = int((time.time() - days * 24 * 60 * 60) * 1000)
        else:
            cutoff_ms = None

        output = pathlib.Path(output_path).absolute()
        history = [DouyinAPI._history_message(m) for m in DouyinAPI._load_private_history(output)]
        had_history = bool(history)
        known_keys = {DouyinAPI._private_message_key(conversation_id, m) for m in history}
        cursor = 0

        for _ in range(max(1, int(max_pages))):
            page, next_cursor = DouyinAPI.get_private_history(
                auth,
                conversation_id,
                conversation_short_id,
                conversation_type=conversation_type,
                cursor=cursor,
                count=count,
                **kwargs,
            )
            before = len(history)
            for message in page:
                if not isinstance(message, dict):
                    continue
                message = DouyinAPI._history_message(message)
                message_key = DouyinAPI._private_message_key(conversation_id, message)
                if message_key not in known_keys:
                    known_keys.add(message_key)
                    history.append(message)

            # 仅增量同步时遇到整页重复才提前停止，首次导出仍继续向前翻页。
            if had_history and len(history) == before:
                break
            if not page or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        names = {}
        if kwargs.get('resolve_names', True):
            names = DouyinAPI._resolve_private_names(
                auth, (m.get('sender_sec_uid') for m in history if not m.get('sender_nickname')),
                name_cache_path=kwargs.get('name_cache_path'), timeout=kwargs.get('timeout', 30),
            )
        own_uid = DouyinAPI._private_own_uid(auth) if history else None
        for i, message in enumerate(history):
            if not message.get('sender_nickname'):
                message['sender_nickname'] = names.get(message.get('sender_sec_uid'))
            sender_uid = str(message.get('sender_uid') or '')
            if own_uid and sender_uid.isdecimal() and int(sender_uid) > 0:
                message['is_self'] = int(sender_uid) == own_uid
            else:
                message.setdefault('is_self', None)
            DouyinAPI._add_private_aweme_url(message)
            history[i] = DouyinAPI._format_history_message(message)
        history.sort(key=DouyinAPI._private_message_sort_key)

        # 筛选一次，共用消息对象，下载成功后的链接同时写入累计文件和时间切片。
        selected = history
        if cutoff_ms is not None:
            selected = [
                m for m in history
                if isinstance(m.get('timestamp_ms'), (int, float)) and m['timestamp_ms'] >= cutoff_ms
            ]
        if download_images:
            export_private_images(selected, image_directory(output), counts=image_counts)
        if download_videos:
            export_private_videos(selected, auth, video_directory(output), counts=video_counts)

        DouyinAPI._write_private_history(output, history)
        if cutoff_ms is not None:
            recent = recent_output_path or recent_history_path(output, days)
            DouyinAPI._write_private_history(recent, selected)
        return selected

    @staticmethod
    def get_device_id(auth, **kwargs) -> str:
        """
        获取设备ID.
        :param auth: DouyinAuth object.
        :return: 设备ID.
        """
        url = "https://www.douyin.com/aweme/v1/web/query/user"
        headers = HeaderBuilder().build(HeaderType.GET)
        refer = "https://www.douyin.com/discover"
        headers.set_header("referer", refer)
        headers.with_uifid(auth)
        params = Params()
        (params
         .with_platform()
         .add_param("publish_video_strategy_type", "2")
         .with_web_id(auth, refer)
         .with_ms_token()
         .add_param('verifyFp', auth.cookie['s_v_web_id'])
         .add_param('fp', auth.cookie['s_v_web_id'])
         .with_a_bogus()
         )
        resp = requests.get(url, params=params.get(), headers=headers.get(), cookies=auth.cookie)
        check_risk_response(resp)
        resp_json = resp.json()
        return resp_json['id']
