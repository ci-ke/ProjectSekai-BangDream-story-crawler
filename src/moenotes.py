import os, asyncio, json, logging, re
from pathlib import Path
from collections.abc import Iterable, Sequence
from enum import Enum
from typing import Any, Callable, TypedDict
from asyncio import Semaphore

from aiohttp import ClientSession, TCPConnector

from . import util
from .util import Mark_multi_lang

CONFIG: dict[str, Any] = json.load(
    open(Path(__file__).parent / 'config.json', encoding='utf8')
)
URLS: dict[str, Any] = CONFIG['urls_bdon']['bdon.moe']
_SAVE_ROOTS: dict[str, str] = URLS['save_roots']  # 服务基址 → 存盘根

# 数据面：国际服（en）与日服（jp）。master 与资源服务按服务器分区：国际服面走默认区
# （metadata.bdon.moe/master、storage-next.bdon.moe/moenotes-assets/current/en/en/），
# 日服面走 /jp/master、.../current/jp/ja/。国际服 dump 的文本表含全部语言列，
# 日服区只发布 ja。CI 的 story_{lang} 全部由国际服面产出（story_jp 来自 en-jp），
# 日服面只用于本地对照。两面各自持有整套 master 与资源缓存
# （bdon-en-master / bdon-jp-master / bdon-en-assets / bdon-jp-assets）。
SIDES: tuple[str, ...] = ('en', 'jp')
SIDE_LANGS: dict[str, tuple[tuple[str, str], ...]] = {
    'en': (
        ('cn', 'cn'),
        ('tw', 'cn'),
        ('en', 'en'),
        ('kr', 'en'),
        # 国际服 dump 的日语列，CI 经 lang_dir 映射到 story_jp
        ('en-jp', 'en'),
    ),
    'jp': (('jp', 'en'),),
}


class Constant:
    # 输出语言 → 剧本 Text 表的多语言字段名（缺失即缺失，不做语言回落）。
    # en-jp 为合成语言：国际服 dump 的日语列，命名 = 来源面-目标语言
    text_field = {
        'jp': 'japanese',
        'en': 'english',
        'tw': 'traditionalChinese',
        'cn': 'simplifiedChinese',
        'kr': 'korean',
        'en-jp': 'japanese',
    }

    # 输出语言 → bdon.moe 剧情页的 locale 路径前缀（zh-CN 为默认根路径）。
    # 用于没有独立 loose 文件（被打进 MNPK pack）的插图/视频链接兜底。
    story_page_locale = {
        'jp': '/ja',
        'en-jp': '/ja',
        'en': '/en',
        'tw': '/zh-tw',
        'cn': '',
        'kr': '/ko',
    }

    band_id_name = {
        1: 'mygo',
        2: 'mujica',
        3: 'yumemita',
        4: 'millsage',
        5: 'kadan',
    }


class Fallback:
    '''目标语言缺失时的回落链（列顺序同 bdon.moe 站点 localizeMasterText）。
    正常数据各语言列齐备时不会触发，仅兜底上游数据漂移；因行为特殊（跨语言取值
    并标注实际语言），独立成类与常规取值路径区分。'''

    # 输出语言缺失时的取用列顺序
    chain: dict[str, tuple[str, ...]] = {
        'cn': (
            'simplifiedChinese',
            'traditionalChinese',
            'japanese',
            'english',
            'korean',
        ),
        'tw': (
            'traditionalChinese',
            'simplifiedChinese',
            'japanese',
            'english',
            'korean',
        ),
        'jp': ('japanese', 'english', 'simplifiedChinese', 'traditionalChinese', 'korean'),
        'en-jp': ('japanese', 'english', 'simplifiedChinese', 'traditionalChinese', 'korean'),
        'kr': ('korean', 'english', 'japanese', 'simplifiedChinese', 'traditionalChinese'),
        'en': ('english', 'japanese', 'simplifiedChinese', 'traditionalChinese', 'korean'),
    }

    # 回落命中时行尾标注实际使用的语言（键为 Text 表字段名）。
    # 标记统一用英语语言标签（[ja] 等），不随 mark_lang 本地化
    mark: dict[str, str] = {
        'japanese': '[ja]',
        'english': '[en]',
        'traditionalChinese': '[zh-Hant]',
        'simplifiedChinese': '[zh-Hans]',
        'korean': '[ko]',
    }

    @staticmethod
    def localize(
        text_row: dict[str, Any] | None, lang: str
    ) -> tuple[str | None, str | None]:
        """按回落链取目标语言文本，返回 (文本, 实际使用的字段名)。"""
        if text_row is None:
            return None, None
        for field in Fallback.chain[lang]:
            value = text_row.get(field)
            if value:
                return value, field
        return None, None

    @staticmethod
    def annotate(text: str, field: str | None, lang: str) -> str:
        """回落命中（实际字段 != 目标字段）时在行尾标注实际语言。"""
        if field and field != Constant.text_field[lang]:
            return text + Fallback.mark[field]
        return text


# Episode 表 _command 列的枚举（游戏内类型名 AdvCommand，见剧本表 _header 列定义）。
# 游戏未公开枚举对照，语义与命名由站点解析器行为、资源名及字段相关性推导，
# 未必与游戏内部一致；未解明的指令只记其携带的字段，未收录的值在解析时退回裸数值。
class AdvCommand(int, Enum):
    CharacterIn = 0            # 角色入场 / 移入
    CharacterOut = 1           # 角色退场 / 移出
    Talk = 2                   # 对话：说话人 + 文本 + 语音。targetStatus = 1 时游戏名框显示
                               # "？？？"（身份未揭示的说话人），2 时隐藏名框（画外音 / 独白）；
                               # 数据均保留真实说话人，输出按站点同款以括注区分。显示名里没有
                               # 真实短名时（舞台名 Doloris、伪装 sakiko_role「仆人」等）另括注短名
    Wait = 3                   # 等待 duration 秒
    WaitParam = 4              # 带参数的条件等待
    TransitionIn = 5           # 转场遮罩盖上：parameter1 色幕淡入，duration = 秒；场景 / 背景 /
                               # 角色切换藏在幕下，与 6 成对（可跨脚本开合）；少量携带
                               # adv_transition_* 遮罩贴图（擦除式转场）
    TransitionOut = 6          # 转场遮罩揭开：色幕淡出露出新场景，字段同 5
    MoveCamera = 7             # 相机移动到目标站位
    Op9 = 9                    # positionType
    Op10 = 10                  # positionType
    Op11 = 11                  # duration
    Op12 = 12                  # parameter1 + positionType
    Op13 = 13                  # positionType + parameter1
    Op14 = 14                  # 字段同 13
    PlayBgm = 15               # 播放 BGM
    Op16 = 16                  # duration + parameter1
    SetExpression = 17         # 切换表情
    Op18 = 18                  # targetName
    Op19 = 19                  # targetName
    Telop = 20                 # 场景字幕（地点 / 时间标题卡，等价 pjsk 的 Telop，无句读）；
                               # 站点同款按场景卡渲染，背景切换后第一条即场景名
    CharacterMotion = 21       # 角色动作 + 表情同步
    LoadCharacterModel = 23    # 载入角色模型（targetAssetName = Live2D 模型路径），登场 / 换装
    Op24 = 24                  # targetName
    ChangeBackground = 25      # 切换背景（targetAssetName = adv_bkg_*）；217 / 333 纯白、
                               # 218 纯黑 = 空屏
    Clip = 26                  # 播放视频（videoID）
    SkippableClip = 27         # 双语义：带 videoID = 播放视频；无 videoID 且 parameter3 =
                               # SkipClipTarget = 视频结束 / 跳过恢复点
    ClipLine = 28              # 视频字幕行（仅存在于视频段内），targetName = 模型名；
                               # 空文本行 = 清除当前字幕（站点同款语义）
    Op29 = 29
    ShowStill = 30             # 过场大图（targetAssetName = adv_still_*）；再次点名 = 隐藏
    PlaySe = 31                # 播放音效
    Op32 = 32                  # targetName + parameter1
    Op33 = 33
    Op34 = 34                  # duration + parameter1
    ChangeTalkWindow = 35      # 切换对话框（targetAssetName = UICenterTalkWindow /
                               # UIDefaultTalkWindow）
    ChatOpen = 36              # 聊天窗开 / 关切换（无文本）：点名新窗口 = 打开
                               # （targetTextIDs = 联系人 / 群名，targetChatID = 机主头像），
                               # 同名再点名 = 关闭；消息可先于开窗指令到达（37 先于 36）。
                               # 输出 = 开窗时单写一行（消息标题）+ 窗口标题（联系人 / 群名，
                               # 与气泡说话人同款解析）；关窗不输出，开合成对只留开窗一行
    ChatMessage = 37           # 聊天气泡：收到的消息（带文本 + targetChatID = 发送者头像；
                               # 站点渲染为聊天窗气泡，含窗口标题与收发方向）；也承载机主
                               # 消息的发送态——紧随同文的 65 重现该气泡，输出以（消息）标记。
                               # parameter3 = 呈现渠道（'1' / '' 气泡为主、'2' 通知中心样式、
                               # '3' 气泡 + 通知、'4' / '22'）；
                               # parameter4 = 'SkipTalkLog' 时游戏对话履历不收录
                               # （输出仍保留，行首以 [SkipLog] 标注）
    ChatStamp = 38             # 聊天贴图（adv_data_chat_*_stamp + System），均带说话人；
                               # 输出 = （消息）说话人：（贴图）
    Op39 = 39
    PostEffect = 43            # 后期滤镜（targetAssetName = adv_effect_posteffect_*，
                               # 含 reminiscence 回忆滤镜）
    FrameOverlay = 44          # 遮幅 / 相框 / 速度线等（targetAssetName = adv_frame_*）。
                               # 另可带 _targetTextIDs 画面文字（如 adv_frame_slander_comment
                               # 的评论卡片）：站点播放器按每卡片 3 个 ID（显示名、账号、正文）
                               # 消费；文本输出把整条指令的 ID 展平，不依赖该分组
    CharacterTransform1 = 46   # 角色变形 / 位移
    CharacterTransform2 = 47   # parameter1
    CharacterTransform3 = 48   # parameter1
    CharacterTransform4 = 49   # parameter1 + positionType
    Op50 = 50                  # duration + parameter1
    Op51 = 51                  # duration
    PlayVoice = 52             # 播放语音
    Op53 = 53                  # duration + parameter1
    StageEffect = 54           # 舞台效果（targetAssetName = adv_effect_spotlight /
                               # adv_effect_stage_*）
    Op56 = 56
    Op57 = 57                  # parameter1
    Op59 = 59
    Op60 = 60                  # positionType
    Op61 = 61                  # positionType
    Op62 = 62                  # positionType
    Op63 = 63                  # positionType
    Op64 = 64                  # positionType
    ChatMessageEx = 65         # 机主自己输入 / 发出的消息（站点命名 chatReply，恒为发出方向）；
                               # tids 常为空，说话人按 targetName 回落解析显示名；
                               # 输出以（消息发送）标记
    CharacterMoveTo = 66       # 角色移动（targetName + positionType + duration），与 0 近似
    Op67 = 67                  # duration + parameter1
    Op68 = 68                  # motionName
    Op69 = 69                  # targetName


def normalize_rows(table_json: Any) -> list[dict[str, Any]]:
    """剥离 master/剧本表 _allData 行字段的前导下划线；抓取失败（字符串）时返回空。"""
    if isinstance(table_json, str):
        return []
    return [
        {k[1:] if k.startswith('_') else k: v for k, v in row.items()}
        for row in table_json.get('_allData', [])
    ]


class Bdon_fetcher(util.Base_fetcher):
    @staticmethod
    def __url_to_save_path(url: str) -> str:
        # 存盘路径 = 剥掉基址（config 的 save_roots：基址 → 存盘根）后的资源路径
        for base, root in _SAVE_ROOTS.items():
            if url.startswith(base):
                return os.path.join(root, url[len(base) :])
        raise RuntimeError(url)

    async def fetch_url_json(
        self,
        url: util.UrlParam,
        extra_record_msg: str = '',
        print_done: bool = False,
        append_save_path: str | None = None,
        compress: bool = False,
        force_online: bool = False,
        force_local: bool = False,
        skip_read: bool = False,
        content_save_edit: Callable | None = None,
        format: str = 'json',
        bypass_urls: frozenset[str] | None = None,
    ) -> Any:
        assert append_save_path is None

        urls = util.normalize_urls(url)
        append_save_path = Bdon_fetcher.__url_to_save_path(urls[0].url)

        return await super().fetch_url_json(
            urls,
            extra_record_msg,
            print_done,
            append_save_path=append_save_path,
            compress=compress,
            force_online=force_online,
            force_local=force_local,
            skip_read=skip_read,
            content_save_edit=content_save_edit,
            format=format,
            bypass_urls=bypass_urls,
        )


class Story_reader(Bdon_fetcher):
    def __init__(
        self,
        side: str = 'en',
        assets_save_dir: str = '.',
        online: bool = True,
        save_assets: bool = True,
        missing_download: bool = True,
        debug_parse: bool = False,
        cg_add_link: bool = True,
        force_master_online: bool = False,
        **args,
    ) -> None:
        util.warn_extra_args(self, args)
        super().__init__(
            assets_save_dir,
            online,
            save_assets,
            missing_download,
            False,
            force_master_online,
        )

        # 输出里的插图/视频外链：新资源站的 current 不再发布 Adv/Still、Cri/Video
        # （均 404），媒体改由 story-pool 的 media map 把逻辑资源名映射到不可变
        # assets/<sha256>.<ext>，按区取 media-maps/{tw|jp}/{advId}.json。
        # 国际服面（含 en-jp 的 story_jp）走 tw 区，日服面走 jp 区。
        # 被打进 MNPK pack 的小资源（loose 文件已清理、直接 URL 会 404）前端也不直链，
        # 而是在浏览器里下载 pack 后切片渲染；这类链接及 media map 缺失/未命中时，
        # 回退到 Moenotes 剧情页（由站点前端自己从 pack 渲染插图），不再使用旧域名。
        self.side = side
        self.debug_parse = debug_parse
        self.cg_add_link = cg_add_link

    def story_page_link(self, adv_id: int, lang: str) -> str:
        return (
            f'https://bdon.moe{Constant.story_page_locale[lang]}/story/{adv_id}'
        )

    def media_map_region(self) -> str:
        """本数据面在 story-pool meta/media-maps 下的区名：国际服共享 tw 区。"""
        return 'tw' if self.side == 'en' else 'jp'

    @staticmethod
    def script_needs_media_map(episode_json: Any, video_json: Any) -> bool:
        """本脚本是否引用了过场大图或视频（只有这两类外链需要 media map）。"""
        for row in normalize_rows(episode_json):
            if row.get('command') == AdvCommand.ShowStill and row.get('targetAssetName'):
                return True
            # 视频以 episode 行里的 videoID 为准：assets 模式下 Video 表可能 skip_read
            if row.get('videoID'):
                return True
        return any(row.get('assetName') for row in normalize_rows(video_json))

    async def fetch_media_map(self, adv_id: int) -> dict[str, Any] | None:
        url = URLS['pool_media_map'].format(
            region=self.media_map_region(), adv_id=adv_id
        )
        data = await self.fetch_url_json(url, compress=True)
        if isinstance(data, dict) and data.get('format') == 'moenotes.story-media-map/1':
            return data
        return None

    async def media_map_if_needed(
        self, adv_id: int, episode_json: Any, video_json: Any
    ) -> dict[str, Any] | None:
        if not self.script_needs_media_map(episode_json, video_json):
            return None
        return await self.fetch_media_map(adv_id)

    @staticmethod
    def _pool_asset_url(asset: Any) -> str | None:
        if isinstance(asset, str) and re.fullmatch(
            r'assets/[0-9a-f]{64}\.(?:png|webp|webm|mp4)', asset
        ):
            return f"{URLS['pool_base']}{asset}"
        return None

    @staticmethod
    def _pool_packed_assets(media_map: dict[str, Any] | None) -> set[str]:
        """被打进 MNPK pack 的资产（其 loose 文件已被清理，直接 URL 会 404）。"""
        if not isinstance(media_map, dict):
            return set()
        packs = media_map.get('packs')
        items = packs.get('items') if isinstance(packs, dict) else None
        if not isinstance(items, list):
            return set()
        packed: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            provides = item.get('provides')
            if isinstance(provides, list):
                packed.update(p for p in provides if isinstance(p, str))
        return packed

    @staticmethod
    def _pool_media_files(
        media_map: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(media_map, dict):
            return {}
        files = media_map.get('commonMediaFiles')
        return files if isinstance(files, dict) else {}

    def resolve_pool_still(
        self, media_map: dict[str, Any] | None, name: str
    ) -> str | None:
        """过场大图 basename → pool 的 textures/<name>[-hash].(png|webp) 对应资源。"""
        files = self._pool_media_files(media_map)
        packed = self._pool_packed_assets(media_map)
        keys = [
            f'textures/{name}.png',
            f'textures/{name}.webp',
            *sorted(
                k
                for k in files
                if k.startswith(f'textures/{name}-')
                and k.lower().endswith(('.png', '.webp'))
            ),
        ]
        for key in keys:
            desc = files.get(key)
            if isinstance(desc, dict):
                asset = desc.get('asset')
                url = self._pool_asset_url(asset)
                if url and isinstance(asset, str) and asset not in packed:
                    return url
        return None

    def resolve_pool_video(
        self, media_map: dict[str, Any] | None, path: str, name: str
    ) -> str | None:
        """视频 assetName → pool 的 videos/<path>|videos/<name> 对应 webm/mp4 资源。"""
        files = self._pool_media_files(media_map)
        packed = self._pool_packed_assets(media_map)
        clean = path.strip('/')
        for key in (
            f'videos/{clean}.webm',
            f'videos/{name}.webm',
            f'videos/{clean}.mp4',
            f'videos/{name}.mp4',
        ):
            desc = files.get(key)
            if isinstance(desc, dict):
                asset = desc.get('asset')
                url = self._pool_asset_url(asset)
                if url and isinstance(asset, str) and asset not in packed:
                    return url
        return None

    def url_suffix(self) -> str:
        """本数据面在 config URLS 键上的后缀：国际服无后缀，日服为 _jp。"""
        return '' if self.side == 'en' else '_jp'

    async def init(
        self,
        session: ClientSession | None = None,
        network_semaphore: Semaphore | None = None,
    ) -> None:
        await super().init(session, network_semaphore)

        master_tables = (
            'MasterAdv',
            'MasterText',
            'MasterCharacter',
            'MasterBand',
            'MasterStoryChapter',
            'MasterStoryEpisode',
            'MasterStoryFriendshipEpisode',
            'MasterCharacterFriendship',
            'MasterStoryLiveResultEpisode',
            'MasterStoryHomeSpotTapTalkEpisode',
            'MasterHomeSpot',
            'MasterBiliAnimeStillSubTitle',
        )
        jsons = await asyncio.gather(
            *[
                self.fetch_url_json(
                    URLS[f'master{self.url_suffix()}'].format(table=table),
                    force_online=self.force_master_online,
                )
                for table in master_tables
            ]
        )
        rows = {
            table: normalize_rows(json) for table, json in zip(master_tables, jsons)
        }

        # 注意：Master 表字段大小写不统一，MasterCharacter/MasterBand 为 nameTextID（大写 ID），
        # 其余多为 nameTextId/advId（小写 d）；剧本 Episode 表为 advTextID（大写 ID）。
        self.master_text = {str(row['id']): row for row in rows['MasterText']}
        self.advs = {row['id']: row for row in rows['MasterAdv']}
        self.characters = {row['id']: row for row in rows['MasterCharacter']}
        # 说话人名条目 → 真实角色 id 的两张表（名字本身仍由 MasterCharacter 的
        # nameTextID / shortNameTextID 指向 MasterText，这里只存角色 id）：
        # 1) stage_aliases：舞台名。Ave Mujica 的 Doloris / Mortis / Timoris / Amoris /
        #    Oblivionis 在 MasterCharacter 里是四段式 nameTextID
        #    （Character_Name_<舞台名>_<真名>，其余角色均为三段），shortNameTextID 则指向
        #    真实角色短名（Character_Short_Name_<真名>）；剧本 Text 表以 adv_<舞台名>
        #    称呼她们（adv_doloris）。两处校验（四段式 + 短名 id 尾段一致）任一不成立即
        #    跳过：上游改版时宁可不标注，也不能张冠李戴。
        # 2) chara_by_key：角色键（短名 id 尾段，如 sakiko）→ 角色 id，供
        #    adv_<角色键>_<后缀> 这种条目用（sakiko_role = 僕人、mutsumi_role2 = 姫 …）。
        #    后缀不参与判断：是不是**另一个人**由显示名里有没有真名来区分。
        self.stage_aliases: dict[str, int] = {}
        self.chara_by_key: dict[str, int] = {}
        for chara in rows['MasterCharacter']:
            chara_id = int(chara['id'])
            short_id = str(chara.get('shortNameTextID') or '')
            parts = str(chara.get('nameTextID') or '').split('_')
            if len(parts) == 4 and parts[:2] == ['Character', 'Name'] and parts[2]:
                if short_id == f'Character_Short_Name_{parts[3]}':
                    self.stage_aliases.setdefault(parts[2].lower(), chara_id)
                else:
                    logging.warning(
                        f'skip stage alias {chara.get("nameTextID")} ({short_id}).'
                    )
            key = short_id.rsplit('_', 1)[-1].lower()
            if key:
                self.chara_by_key.setdefault(key, chara_id)
        self.bands = {row['id']: row for row in rows['MasterBand']}
        self.story_chapters = rows['MasterStoryChapter']
        # 剧情表各自以本表 _id 为键（getter 的入口 id），行内 advId 用于定位脚本
        self.story_episodes = {row['id']: row for row in rows['MasterStoryEpisode']}
        self.friendship_episodes = {
            row['id']: row for row in rows['MasterStoryFriendshipEpisode']
        }
        self.live_result_episodes = {
            row['id']: row for row in rows['MasterStoryLiveResultEpisode']
        }
        self.home_talk_episodes = {
            row['id']: row for row in rows['MasterStoryHomeSpotTapTalkEpisode']
        }
        self.friendships = {
            row['id']: row for row in rows['MasterCharacterFriendship']
        }
        self.home_spots = {row['id']: row for row in rows['MasterHomeSpot']}
        # 动画 still 内嵌文字的翻译（站点用 MasterBiliAnimeStillSubTitle 叠加显示字幕）：
        # asset 名 → [(episodeIndexOpen, episodeIndexClose, textID)]
        self.still_captions: dict[str, list[tuple[int, int, str]]] = {}
        for row in rows['MasterBiliAnimeStillSubTitle']:
            asset = str(row.get('episodeAssetName') or '')
            if asset and row.get('textID'):
                self.still_captions.setdefault(asset, []).append(
                    (
                        int(row.get('episodeIndexOpen') or 0),
                        int(row.get('episodeIndexClose') or 0),
                        str(row['textID']),
                    )
                )
        self.home_spots_by_adv = {
            row['advId']: row for row in rows['MasterHomeSpot'] if row.get('advId')
        }
        # 被各剧情主表引用的 advId（归属判定时引用优先于脚本名前缀）
        self.referenced_advs: set[int] = (
            {row['advId'] for row in self.story_episodes.values()}
            | {row['advId'] for row in self.friendship_episodes.values()}
            | {row['advId'] for row in self.live_result_episodes.values()}
            | {row['advId'] for row in self.home_talk_episodes.values()}
            | set(self.home_spots_by_adv)
        )

    def get_text_marked(self, text_row: dict[str, Any] | None, lang: str) -> str:
        """台词文本；目标语言缺失时按 Fallback 回落并在行尾标注实际语言。"""
        text, field = Fallback.localize(text_row, lang)
        if text is None:
            return ''
        return Fallback.annotate(text, field, lang)

    def get_master_text(self, text_id: Any, lang: str) -> str | None:
        """MasterText 文案（标题/章节/角色名等），回落不标注。"""
        if not text_id:
            return None
        text, _ = Fallback.localize(self.master_text.get(str(text_id)), lang)
        return text

    def get_adv_title(self, adv_id: int, lang: str) -> str:
        adv = self.advs.get(adv_id)
        if adv is None:
            return ''
        return self.get_master_text(adv.get('titleTextId'), lang) or ''

    def get_chara_name(self, chara_id: Any, lang: str, short: bool = False) -> str:
        chara = self.characters.get(chara_id)
        if chara is None:
            return ''
        key = 'shortNameTextID' if short else 'nameTextID'
        return self.get_master_text(chara.get(key), lang) or ''

    def _real_chara_id(self, speaker_key: str) -> int | None:
        """说话人名条目键（已去 adv_、转小写）→ 真实角色 id；认不出返回 None。

        ① 四段式舞台名（doloris / mortis …）直接查 stage_aliases；
        ② adv_<角色键>_<后缀> 取角色键对应的角色——后缀是 _role（身份伪装）、
           _child（幼年）还是 _maybe（未确定身份）都不影响，因为「是不是**另一个人**」
           交给显示名判断（见 annotate_real_name），不在这里枚举后缀。
        角色键全部来自 MasterCharacter 的 shortNameTextID，不解析任何资源路径。"""
        alias = self.stage_aliases.get(speaker_key)
        if alias is not None:
            return alias
        char_key, _, suffix = speaker_key.partition('_')
        if not suffix:
            return None
        return self.chara_by_key.get(char_key)

    def annotate_real_name(
        self, chara_id: int | None, display: str, lang: str, mark_lang: str
    ) -> str:
        """显示名里没有真实短名时才括注：Doloris（初华）、仆人（祥子）。

        判据是「短名不在显示名里」：亲属（宁月的父亲）、幼年（幼年凪）、存疑身份（睦？）
        等本来就带着真名的显示名不会再标一遍，「称呼另一个人」的条目（必有真名在显示名
        里）也就天然被排除了——不需要维护亲属后缀名单。
        chara_id 缺失、display 为空或短名缺失时原样返回（宁缺不错）。"""
        if not display or chara_id is None:
            return display
        short_name = self.get_chara_name(chara_id, lang, short=True)
        if not short_name or short_name in display:
            return display
        return (
            display
            + Mark_multi_lang['('][mark_lang]
            + short_name
            + Mark_multi_lang[')'][mark_lang]
        )

    def get_band_name(self, band_id: Any, lang: str) -> str:
        band = self.bands.get(band_id)
        if band is None:
            return Constant.band_id_name.get(band_id, '')
        return (
            self.get_master_text(band.get('nameTextID'), lang)
            or Constant.band_id_name.get(band_id, '')
        )

    def get_still_caption(self, asset: str, index: Any, lang: str) -> str:
        """动画 still 图内文字（站点由 MasterBiliAnimeStillSubTitle 叠加显示）。
        行号需落在条目区间内；日文列是图内文字的原文转录，jp 直接取用（为空则无，
        不回落其他语言），其余语言按回落链取翻译。不在显示区间内的重现不配说明。"""
        if index is None:
            return ''
        try:
            position = int(index)
        except (TypeError, ValueError):
            return ''
        for open_, close_, text_id in self.still_captions.get(asset, ()):
            if open_ <= position <= close_:
                row = self.master_text.get(str(text_id))
                if lang == 'jp':
                    caption = (row or {}).get('japanese') or ''
                else:
                    caption = self.get_master_text(text_id, lang) or ''
                return re.sub(r'\s*\n+\s*', ' ', caption).strip()
        return ''

    def get_target_name(
        self,
        target_name: str,
        text_lookup: dict[str, dict[str, Any]],
        lang: str,
        mark_lang: str,
    ) -> str:
        """targetName（模型名/聊天发送者 id）解析显示名：按 ・ 分隔逐段查本剧本
        Text 表的名字条目——直接 id 优先（聊天发送者如 advchat_miku_01），未命中
        再试 adv_ 前缀（模型名如 raika → adv_raika，站点 modelName 同款两级回落），
        仍未命中的段保留原名，多段用 " & " 连接。解析出名字的段另按
        _real_chara_id + annotate_real_name 括注真实角色短名。"""
        names = []
        for part in target_name.split('・'):
            if not part:
                continue
            name_row = text_lookup.get(part) or text_lookup.get('adv_' + part)
            name = self.get_text_marked(name_row, lang) if name_row else ''
            # 显示名里没有真实短名时括注；未解析出名字时不标注裸 id
            display = util.newlines_to_spaces(name or part)
            if name:
                key = part.lower()
                if key.startswith('adv_'):
                    key = key[len('adv_'):]
                display = self.annotate_real_name(
                    self._real_chara_id(key), display, lang, mark_lang
                )
            names.append(display)
        return ' & '.join(names)

    def read_script(
        self,
        episode_json: dict[str, Any] | str,
        text_json: dict[str, Any] | str,
        video_json: dict[str, Any] | str,
        lang: str,
        mark_lang: str,
        adv_id: int,
        media_map: dict[str, Any] | None = None,
    ) -> str:
        if isinstance(episode_json, str):
            return episode_json
        if isinstance(text_json, str):
            return text_json

        episode_rows = normalize_rows(episode_json)
        text_lookup = {str(row['id']): row for row in normalize_rows(text_json)}
        video_rows = {
            int(row['id']): row
            for row in normalize_rows(video_json)
            if row.get('id') is not None
        }

        body = ''
        debug = self.debug_parse
        telop_pending = False  # Telop 之后的下一条输出需先补一个空行（Telop 独立段落、上下恰好各一空行）
        last_marker = ''  # 上一条输出的背景资源名；仅紧邻的同资源背景指令折叠，台词输出后清空
        shown_still: str | None = None  # 当前显示中的过场大图（站点同款语义：再次点名 = 隐藏）
        last_still: str | None = None  # 最近一次输出过的大图资源；背景切换后允许再次输出
        chat_window: str | None = None  # 当前打开的聊天窗（cmd 36 的 targetName）；同名再点名 = 关窗

        def speaker_of(row: dict[str, Any]) -> str:
            """本行说话人（chat 窗标题同款）：_targetTextIDs 可多人，逐个查本剧本
            Text 表后用 " & " 连接，条目缺失时保留裸 id；显示名里没有真实短名时另
            括注（见 annotate_real_name）。tids 为空时按 targetName 回落解析显示名
            （站点 speakerOf 同款），括注由 get_target_name 负责、此处不可再包一层。
            ChatMessageEx（65）常缺 tids，不回落会以裸 id 作说话人，与同文配对
            ChatMessage（37）的显示名行并排出现时突兀。"""
            names = []
            for target_id in row.get('targetTextIDs') or []:
                target_id = str(target_id)
                speaker_row = text_lookup.get(target_id)
                name = (
                    self.get_text_marked(speaker_row, lang)
                    if speaker_row
                    else ''
                )
                # 显示名里没有真实短名时括注；条目缺失保留裸 id、不括注
                display = util.newlines_to_spaces(name or target_id)
                if name:
                    key = target_id.lower()
                    if key.startswith('adv_'):
                        key = key[len('adv_'):]
                    display = self.annotate_real_name(
                        self._real_chara_id(key), display, lang, mark_lang
                    )
                names.append(display)
            speaker = ' & '.join(names)
            # get_target_name 内部已含真实名括注，此处不可再包一层
            if not speaker and row.get('targetName'):
                return self.get_target_name(
                    row['targetName'], text_lookup, lang, mark_lang
                )
            return speaker

        # 遍历 Episode 指令流（数组顺序即剧本顺序，勿用 _index 当行号）
        in_clip = False  # 视频播放中：26/27 带 videoID 开始，27 带 SkipClipTarget 参数结束
        for row in episode_rows:
            raw_command: Any = row.get('command')
            try:
                command = AdvCommand(raw_command)
            except ValueError:
                command = raw_command  # 新版本新增指令：退回裸数值
            # debug_parse：输出行前缀该行所属的 Episode 行号（_index），便于与原始指令流逐行对照
            prefix = f"[{row['index']}]" if debug and row.get('index') is not None else ''
            if command in (AdvCommand.Clip, AdvCommand.SkippableClip):
                video_id = row.get('videoID')
                video_row = video_rows.get(int(video_id)) if video_id else None
                if video_row and video_row.get('assetName'):
                    # 视频段开始：输出视频链接与 Video 表的场景说明（note 为官方日文原文）
                    in_clip = True
                    if telop_pending:
                        body += '\n'
                        telop_pending = False
                    path = str(video_row['assetName']).replace('\\', '/').strip('/')
                    video_link = (
                        self.resolve_pool_video(
                            media_map, path, path.rsplit('/', 1)[-1]
                        )
                        or self.story_page_link(adv_id, lang)
                    )
                    body += (
                        prefix
                        + Mark_multi_lang['video'][mark_lang]
                        + video_link
                        + Mark_multi_lang[')'][mark_lang]
                        + '\n'
                    )
                    note = util.newlines_to_spaces(str(video_row.get('note') or '')).strip()
                    if note:
                        body += (
                            prefix
                            + Mark_multi_lang['still caption'][mark_lang]
                            + note
                            + '\n'
                        )
                    last_marker = ''
                elif row.get('parameter3') == 'SkipClipTarget':
                    in_clip = False
            adv_text_id = row.get('advTextID')

            if command is AdvCommand.FrameOverlay and row.get('targetTextIDs'):
                # 画面文字覆盖层（如 adv_frame_slander_comment 的评论卡片）：文本在
                # _targetTextIDs（该指令的 _advTextID 恒为空）。同一指令的文本按原顺序
                # 整条展平成一行，字段间以 " | " 分隔（同项目多值连接的 ASCII 风格，
                # 如说话人 " & "），不按卡片再分组（分组规则随资源而异）。
                # 覆盖层不改变背景，last_marker 不动（同聊天消息）。
                fields = [
                    util.newlines_to_spaces(
                        self.get_text_marked(
                            text_lookup.get(str(text_id)), lang
                        )
                    ).strip()
                    for text_id in row['targetTextIDs']
                ]
                line_text = ' | '.join(field for field in fields if field)
                if not line_text:
                    continue  # 文本缺失/全空：不输出空标记行
                if telop_pending:
                    body += '\n'
                    telop_pending = False
                body += (
                    prefix
                    + Mark_multi_lang['screen text'][mark_lang]
                    + line_text
                    + '\n'
                )
            elif adv_text_id or command is AdvCommand.ChatStamp:
                # 凡 _advTextID 非空即有文本输出（Talk / Telop / ChatMessage / ChatMessageEx /
                # ClipLine 均可携带），不按 command 白名单筛选，否则会丢聊天气泡与视频字幕；
                # 聊天贴图（38）无文本行也照录，内容直接记作（贴图）
                if command is AdvCommand.ChatStamp:
                    text = Mark_multi_lang['stamp'][mark_lang]
                else:
                    text = util.newlines_to_spaces(
                        self.get_text_marked(text_lookup.get(str(adv_text_id)), lang)
                    )
                if not text.strip():
                    continue  # 文本缺失/全空的行不输出（站点同样跳过），避免孤立的"说话人："

                if command is AdvCommand.ClipLine and in_clip:
                    # 视频字幕行：带 targetName（模型名）时附在标记后
                    if telop_pending:
                        body += '\n'
                        telop_pending = False
                    subtitle_name = row.get('targetName') or ''
                    if subtitle_name:
                        subtitle_name = self.get_target_name(
                            subtitle_name, text_lookup, lang, mark_lang
                        )
                        if mark_lang != 'cn':
                            subtitle_name = ' ' + subtitle_name  # 英文标记与名字间补空格
                    body += (
                        prefix
                        + Mark_multi_lang['subtitle'][mark_lang]
                        + subtitle_name
                        + Mark_multi_lang[':'][mark_lang]
                        + text
                        + '\n'
                    )
                    last_marker = ''
                elif command is AdvCommand.Telop:  # 场景字幕，独立段落（pjsk Telop 样式：上下恰好各一空行，不叠加）
                    if body and not body.endswith('\n\n'):
                        body += '\n'
                    body += (
                        prefix
                        + Mark_multi_lang['['][mark_lang]
                        + text
                        + Mark_multi_lang[']'][mark_lang]
                        + '\n'
                    )
                    telop_pending = True
                    last_marker = ''
                else:
                    # 说话人可多人（_targetTextIDs 列表），逐个解析后用英文 " & " 连接
                    speaker = speaker_of(row)
                    status = row.get('targetStatus')
                    if command is AdvCommand.Talk and speaker and status in (1, 2):
                        # 1 = 游戏名框显示"？？？"（身份未揭示的说话人），2 = 游戏隐藏
                        # 名框（画外音/独白）；数据均保留真实说话人，故还原游戏表现并以括注
                        # 注明身份，避免与旁白混淆（站点同款区分）
                        wrapped = Mark_multi_lang['hidden name'][mark_lang].format(speaker)
                        speaker = (
                            Mark_multi_lang['mystery'][mark_lang] + wrapped
                            if status == 1
                            else wrapped
                        )
                    line = f"{speaker}{Mark_multi_lang[':'][mark_lang]}{text}\n"
                    if command in (
                        AdvCommand.ChatMessage,
                        AdvCommand.ChatMessageEx,
                        AdvCommand.ChatStamp,
                    ):
                        # 手机消息（聊天窗气泡）：行前加标记——收到的消息、机主消息的发送态
                        # （37）与聊天贴图（38）用（消息），机主输入/发送（65）用（消息发送）。
                        # 65 与紧随的同文 37 是同一气泡的输入态→发送态渲染对，线性记录
                        # 两条都保留
                        mark_key = (
                            'message send'
                            if command is AdvCommand.ChatMessageEx
                            else 'message'
                        )
                        line = Mark_multi_lang[mark_key][mark_lang] + line
                    else:
                        last_marker = ''
                    # parameter4 = SkipTalkLog：游戏对话履历（talk log）不收录的行，线性
                    # 记录仍保留、行首加 [SkipLog]（特殊标记不分语言，在消息标记之后拼接
                    # 以保持在行首）
                    if row.get('parameter4') == 'SkipTalkLog':
                        line = '[SkipLog] ' + line
                    if telop_pending:
                        body += '\n'
                        telop_pending = False
                    body += prefix + line
            elif command is AdvCommand.ChatOpen:
                # 聊天窗开/关（含自身状态的括号输出）：同名再点名 = 关窗（站点同款状态机，
                # 但不做站点那套"消息先于开窗"的排队补偿——文本是线性记录，36 行本身
                # 即开窗事件，照实写在它自己的位置上）。只写开窗那一行，关窗不产出，
                # 故开合成对时窗口标题只出现一次；窗口内消息先于 36 到达时（站点
                # parser 允许的乱序），标题会落在消息之后，与（背景切换）同款忠实标记。
                # 标题取 _targetTextIDs（联系人/群名）解析出的显示名，与气泡说话人同款；
                # _targetChatID 是机主头像（MasterAdvChat），不参与文本。
                window = str(row.get('targetName') or '')
                if chat_window != window:
                    chat_window = window
                    title = speaker_of(row)
                    if title:
                        if telop_pending:
                            body += '\n'
                            telop_pending = False
                        body += (
                            prefix
                            + Mark_multi_lang['message title'][mark_lang]
                            + title
                            + '\n'
                        )
                        last_marker = ''
                else:
                    chat_window = None  # 同名再点名 = 关窗（不产出）
            elif command is AdvCommand.ChangeBackground:
                # 背景采用"老实标记"，与站点的渲染模型刻意不同：
                # 站点只渲染"当前画面"，会吞掉与当前显示相同的重指（A→台词→A）、
                # 未落地就被覆盖的过渡切换（A→B→台词 只出 B）；纯色转场图（217/333 白、
                # 218 黑，发布服务未导出图）也不渲染。
                # 文本输出是线性记录，这些事件各有含义（时间/镜头的切分），因此每条 cmd 25 都
                # 输出（背景切换），仅紧邻同资源的重复指令折叠为一条；空白屏同样按（背景切换）标记。
                bg_asset = str(row.get('targetAssetName') or '')
                if not bg_asset:
                    continue  # 无资源的背景指令：站点忽略
                if last_marker != bg_asset:
                    if telop_pending:
                        body += '\n'
                        telop_pending = False
                    body += prefix + Mark_multi_lang['background'][mark_lang] + '\n'
                    last_marker = bg_asset
                    last_still = None  # 场景切换：同一张大图可重新输出
            elif command is AdvCommand.ShowStill:  # 过场大图（站点同款状态机）
                # 每条 cmd 30（资源 A）的判定：
                #   1) A == shown_still（A 正在屏幕上）？——是：本条是"隐藏"指令，收起并不输出；
                #   2) 否则是"显示"指令：A == last_still（A 最近输出过、且期间背景未变）？
                #      ——是：同场景重显（显示/隐藏对的回摆），压掉不输出；
                #   3) 否则输出（插入CG）行（行号命中 MasterBiliAnimeStillSubTitle 区间再带（说明））。
                # shown_still 只被显示/隐藏指令对翻转，回答"这条指令是开还是关"；
                # last_still 只在真正输出时更新、在背景切换时清空，回答"这次要不要再写一行"。
                # 注意 last_still 只记"上一次输出的那张"：A→B→A 会输出两次（站点同样如此）。
                asset = str(row.get('targetAssetName') or '').replace('\\', '/').strip('/')
                if not asset:
                    continue  # 无资源的 still 指令：站点忽略
                if asset == shown_still:
                    shown_still = None  # 隐藏
                else:
                    shown_still = asset
                    if asset != last_still:
                        last_still = asset
                        still_name = asset.rsplit('/', 1)[-1]
                        if telop_pending:
                            body += '\n'
                            telop_pending = False
                        if self.cg_add_link:  # 仿 pjsk：链接替换资源名
                            cg_text = (
                                self.resolve_pool_still(media_map, still_name)
                                or self.story_page_link(adv_id, lang)
                            )
                        else:
                            cg_text = still_name
                        body += (
                            prefix
                            + Mark_multi_lang['cg'][mark_lang]
                            + cg_text
                            + Mark_multi_lang[')'][mark_lang]
                            + '\n'
                        )
                        caption = self.get_still_caption(asset, row.get('index'), lang)
                        if caption:
                            body += (
                                prefix
                                + Mark_multi_lang['still caption'][mark_lang]
                                + caption
                                + '\n'
                            )
                        last_marker = ''
            elif command is AdvCommand.TransitionIn:
                # 转场遮罩盖上（详见 AdvCommand 注释）。只标切入点，揭开（cmd 6）不标注；
                # 行内标记、自身不增删空行，与（背景切换）同款；但作为"下一条输出"须照常
                # 消费 Telop 的待补空行，否则 Telop 的"上下恰好各一空行"会被挤到标记之后。
                # 遮罩盖着发生的场景切换（如 cmd 25）照常随指令流输出，不动 last_marker
                if telop_pending:
                    body += '\n'
                    telop_pending = False
                body += prefix + Mark_multi_lang['transition'][mark_lang] + '\n'
            elif self.debug_parse:
                body += prefix + f"cmd-{command}: {row.get('targetName')}\n"

        return body.strip()


class Bdon_getter(Bdon_fetcher, util.Base_getter):
    def __init__(
        self,
        reader: Story_reader,
        save_dir: str = '.',
        assets_save_dir: str = '.',
        online: bool = True,
        save_assets: bool = True,
        parse: bool = True,
        missing_download: bool = True,
        compress_assets: bool = False,
        force_master_online: bool = False,
        lang_dir: dict[str, str] | None = None,
        **args,
    ) -> None:
        util.warn_extra_args(self, args)
        super().__init__(
            save_dir,
            assets_save_dir,
            online,
            save_assets,
            parse,
            missing_download,
            compress_assets,
            force_master_online,
        )

        self.reader = reader
        # 输出语言 → 存储目录名的接管映射（如 en-jp → jp，写 story_jp）；
        # 未命中的语言按原样使用
        self.lang_dir = lang_dir or {}

    def format_dir(self, lang: str) -> str:
        """save_dir 模板按（可能被接管的）语言名展开。"""
        return self.save_dir.format(lang=self.lang_dir.get(lang, lang))

    def tell_ids(self) -> list[int]:
        """该类别各自 master 表的全部 id，升序。"""
        raise NotImplementedError

    async def get(self, master_id: int, langs: Sequence[tuple[str, str]] | None = None) -> None:
        raise NotImplementedError

    async def fetch_script(self, script: str) -> tuple[Any, Any, Any]:
        # 剧本表按数据面取自对应服务器的发布段（国际服 zh-Hans / 日服 ja）
        suffix = self.reader.url_suffix()
        # Episode 需读出内容才能判断是否引用视频（不可 skip_read），文本仍按需跳读
        episode_json, text_json = await asyncio.gather(
            self.fetch_url_json(
                URLS[f'episode_asset{suffix}'].format(script=script),
                script,
                compress=self.compress_assets,
            ),
            self.fetch_url_json(
                URLS[f'text_asset{suffix}'].format(script=script),
                script,
                compress=self.compress_assets,
                skip_read=not self.parse,
            ),
        )
        # 仅引用了视频的脚本才抓 Video 表（含视频 URL 的 assetName 与场景说明 note）
        video_json: Any = ''
        if isinstance(episode_json, dict) and any(
            row.get('_videoID') for row in episode_json.get('_allData', [])
        ):
            video_json = await self.fetch_url_json(
                URLS[f'video_asset{suffix}'].format(script=script),
                script,
                compress=self.compress_assets,
                skip_read=not self.parse,
            )
        return episode_json, text_json, video_json

    async def write_script(
        self,
        adv_id: int,
        script: str,
        index_regex: str,
        path_of: Callable[[str], str],
        title_of: Callable[[str], str],
        synopsis_of: Callable[[str], str | None],
        langs: Sequence[tuple[str, str]] | None = None,
        folder_regs: Sequence[str] = (),
    ) -> None:
        """抓取本数据面的剧本表并向各语言目录写出；文件头首行固定 `advId:脚本名 标题`
        （advId = MasterAdv._id，对应站点 /story/<advId>）。
        index_regex 匹配文件名中稳定的首段索引用于改名/清理。
        folder_regs 对各层编号前缀文件夹做同机制去重：由内向外登记（[0] 为文件的
        直接父目录，[1] 为其父目录……），目录名里的章节名/乐队名/角色名等 master
        数据变化会让新文件落进改名后的新文件夹，不去重就残留内容重复的孤儿目录；
        正则须匹配该层名字的编号前缀（band/special 为 `07 xxx` 或无乐队名的
        `33：xxx`，friendship 为 `0102 xxx`，故不含尾随空格）。
        langs 缺省取本数据面的语言组（SIDE_LANGS）。"""
        if langs is None:
            langs = SIDE_LANGS[self.reader.side]
        episode_json, text_json, video_json = await self.fetch_script(script)

        if not self.parse:
            # assets 模式也预取外链解析所需的 pool media map（仅引用图片/视频的脚本）；
            # episode_json 始终真实读取，text/video 表在此模式下可能 skip_read 不参与判定
            if not util.judge_need_skip(episode_json):
                await self.reader.media_map_if_needed(
                    adv_id, episode_json, video_json
                )
            logging.info(f'fetch bdon script {script} done (assets only).')
            return

        if util.judge_need_skip(episode_json, text_json, video_json):
            # 任一表网络抓取失败（'ERROR: ...'）即整个脚本跳过不写；
            # offline+missing（'Missing asset'）不算失败，照常写入占位正文
            # （video_json 无视频时为空串天然放行，缺失时 normalize_rows 退化为空视频表）
            logging.warning(f'skip bdon script {script} (fetch failed).')
            return

        media_map = await self.reader.media_map_if_needed(
            adv_id, episode_json, video_json
        )

        for lang, mark_lang in langs:
            file_path = path_of(lang)
            if folder_regs:
                # 仿 bang 的分层去重。必须从最外层开始收敛：若内层先行，尚不存在
                # 的新外层目录会被提前 makedirs 成空壳，轮到外层去重时空壳与装着
                # 旧内容的旧目录构成"同编号两项"，旧目录连兄弟文件一起被误删。
                # 每层去重（单个旧目录走改名、内容随迁不丢）后确保目录存在，
                # 内层路径随外层新名逐层重建
                cur_dir = os.path.split(file_path)[0]
                names: list[str] = []
                for _ in folder_regs:
                    cur_dir, name = os.path.split(cur_dir)
                    names.append(name)
                os.makedirs(cur_dir, exist_ok=True)
                for reg, name in zip(reversed(folder_regs), reversed(names)):
                    cur_dir = os.path.join(cur_dir, name)
                    util.remove_olds_or_rename_old(cur_dir, reg)
                    os.makedirs(cur_dir, exist_ok=True)
                file_path = os.path.join(cur_dir, os.path.basename(file_path))
            else:
                os.makedirs(os.path.split(file_path)[0], exist_ok=True)
            util.remove_olds_or_rename_old(file_path, index_regex)
            title = title_of(lang)
            name = f'{adv_id}:{script} {title}'.strip() if title else f'{adv_id}:{script}'
            with open(file_path, 'w', encoding='utf8') as f:
                f.write(name + '\n\n')
                synopsis = synopsis_of(lang)
                if synopsis:
                    f.write(util.newlines_to_spaces(synopsis) + '\n\n')
                f.write(
                    self.reader.read_script(
                        episode_json, text_json, video_json, lang, mark_lang,
                        adv_id, media_map,
                    )
                    + '\n'
                )

        logging.info(f'get bdon script {script} done.')


class Band_story_getter(Bdon_getter):
    # story_{lang} 下的固定子路径；Special_story_getter 反转 _chapter_wanted 口径并
    # 复用其余全部逻辑（目录结构/命名/编号与 band 完全一致）
    _story_dir = 'band'

    @staticmethod
    def _chapter_wanted(chapter: dict[str, Any]) -> bool:
        """band 只收普通章；特殊剧情章（chapter.json 的 _isSpecialStory）归 special。"""
        return not chapter.get('isSpecialStory')

    def __init__(
        self,
        reader: Story_reader,
        save_dir: str = '.',
        assets_save_dir: str = '.',
        online: bool = True,
        save_assets: bool = True,
        parse: bool = True,
        missing_download: bool = True,
        maxlen_chapterId_episodeNumber: tuple[int, int] = (2, 2),
        compress_assets: bool = False,
        force_master_online: bool = False,
        lang_dir: dict[str, str] | None = None,
        **args,
    ) -> None:
        util.warn_extra_args(self, args)
        super().__init__(
            reader,
            os.path.join(save_dir, 'story_{lang}', self._story_dir),
            assets_save_dir,
            online,
            save_assets,
            parse,
            missing_download,
            compress_assets,
            force_master_online,
            lang_dir=lang_dir,
        )
        self.maxlen_chapterId_episodeNumber = maxlen_chapterId_episodeNumber

    def tell_ids(self) -> list[int]:
        # MasterStoryEpisode._id，按 _chapter_wanted 口径筛选所属章
        wanted_chapters = {
            c['id'] for c in self.reader.story_chapters if self._chapter_wanted(c)
        }
        return sorted(
            episode_id
            for episode_id, episode in self.reader.story_episodes.items()
            if episode['chapterId'] in wanted_chapters
        )

    async def get(self, episode_id: int, langs: Sequence[tuple[str, str]] | None = None) -> None:
        reader = self.reader
        episode = reader.story_episodes[episode_id]
        adv_id: int = episode['advId']
        script: str = reader.advs[adv_id]['advEpisodeAsset']
        chapter = next(
            c for c in reader.story_chapters if c['id'] == episode['chapterId']
        )
        if not self._chapter_wanted(chapter):
            # 不属于本 getter 的章（tell_ids 已按章过滤，此处兜底直接调用/按章抓取的入口）
            logging.info(
                f'skip bdon {self._story_dir} story episode {episode_id}'
                f' (isSpecialStory={chapter.get("isSpecialStory")}).'
            )
            return
        band_id = chapter['bandId']
        chapter_id: int = chapter['id']
        ep_number: int = episode['episodeNumber']
        is_another: bool = bool(episode['isAnotherEpisode'])
        is_extra: bool = bool(episode['isExtraEpisode'])
        chara_id = episode.get('characterId')
        description_id = episode.get('descriptionTextId')

        def filename(lang: str) -> str:
            title = reader.get_adv_title(adv_id, lang)
            # 编号 = 章节-话（均为主表原值）：视角故事（another story）的 episodeNumber
            # 与正篇重叠，用 another- 前缀并附角色名；番外（extra）用 extra- 前缀
            chapter_episode = (
                f'{chapter_id:0{self.maxlen_chapterId_episodeNumber[0]}d}'
                + f'-{ep_number:0{self.maxlen_chapterId_episodeNumber[1]}d}'
            )
            prefix = 'another-' if is_another else 'extra-' if is_extra else ''
            return util.valid_filename(f'{prefix}{chapter_episode} {title_of(lang)}' + '.txt')

        def path_of(lang: str) -> str:
            chapter_name = reader.get_master_text(chapter['nameTextId'], lang)
            band_name = reader.get_band_name(band_id, lang)
            chapter_part = f'：{chapter_name}' if chapter_name else ''
            folder = util.valid_filename(
                # 编号用章节 _id 而非 bandId：同一乐队的多个章节 bandId 重复；
                # 乐队名缺失时留空，冒号紧跟章节编号（无"01 ：xxx"式空格）
                (
                    f'{chapter_id:02d} {band_name}{chapter_part}'
                    if band_name
                    else f'{chapter_id:02d}{chapter_part}'
                ),
                True,
            )
            return os.path.join(self.format_dir(lang), folder, filename(lang))

        def title_of(lang: str) -> str:
            title = reader.get_adv_title(adv_id, lang)
            # 视角故事标题后附角色短名（文件名与文件头一致）
            if is_another:
                chara_name = reader.get_chara_name(chara_id, lang, short=True)
                if chara_name:
                    title = f'{title} ({chara_name})' if title else chara_name
            return title

        def synopsis_of(lang: str) -> str | None:
            return reader.get_master_text(description_id, lang)

        await self.write_script(
            adv_id,
            script,
            r'(another-\d+-\d+|extra-\d+-\d+|\d+-\d+) ',
            path_of,
            title_of,
            synopsis_of,
            langs,
            folder_regs=(r'(\d+)',),
        )

class Special_story_getter(Band_story_getter):
    """特殊剧情章 getter：目录结构与命名逻辑和 band 完全一致（目录仍按
    `章节id 乐队名：章节名` 组织），仅收 chapter.json 的 _isSpecialStory 章，
    写 story_{lang}/special。"""

    _story_dir = 'special'

    @staticmethod
    def _chapter_wanted(chapter: dict[str, Any]) -> bool:
        """只收特殊剧情章（chapter.json 的 _isSpecialStory）。"""
        return bool(chapter.get('isSpecialStory'))


class Friendship_story_getter(Bdon_getter):
    def __init__(
        self,
        reader: Story_reader,
        save_dir: str = '.',
        assets_save_dir: str = '.',
        online: bool = True,
        save_assets: bool = True,
        parse: bool = True,
        missing_download: bool = True,
        maxlen_friendshipId_episodeNumber: tuple[int, int] = (4, 2),
        compress_assets: bool = False,
        force_master_online: bool = False,
        lang_dir: dict[str, str] | None = None,
        **args,
    ) -> None:
        util.warn_extra_args(self, args)
        super().__init__(
            reader,
            os.path.join(save_dir, 'story_{lang}', 'friendship'),
            assets_save_dir,
            online,
            save_assets,
            parse,
            missing_download,
            compress_assets,
            force_master_online,
            lang_dir=lang_dir,
        )
        self.maxlen_friendshipId_episodeNumber = maxlen_friendshipId_episodeNumber

    def tell_ids(self) -> list[int]:
        return sorted(self.reader.friendship_episodes)  # MasterStoryFriendshipEpisode._id

    async def get(self, episode_id: int, langs: Sequence[tuple[str, str]] | None = None) -> None:
        reader = self.reader
        episode = reader.friendship_episodes[episode_id]
        adv_id: int = episode['advId']
        script: str = reader.advs[adv_id]['advEpisodeAsset']
        pair = reader.friendships[episode['characterFriendshipId']]
        id_a, id_b = pair['masterCharacterIdA'], pair['masterCharacterIdB']
        # 组合编号直接用 master 的 friendshipId（角色A id + 角色B id 拼接码，如 102=灯×爱音），
        # 不连续但稳定；补零到 4 位保证目录按数值排序
        friendship_id: int = pair['id']
        ep_number: int = episode['episodeNumber']

        def path_of(lang: str) -> str:
            folder = util.valid_filename(
                f'{friendship_id:0{self.maxlen_friendshipId_episodeNumber[0]}d} '
                + f'{reader.get_chara_name(id_a, lang)}×{reader.get_chara_name(id_b, lang)}',
                True,
            )
            return os.path.join(self.format_dir(lang), folder, filename(lang))

        def filename(lang: str) -> str:
            title = reader.get_adv_title(adv_id, lang)
            # 文件名带完整编号 friendshipId-话号（如 0102-01），全局唯一
            return util.valid_filename(
                f'{friendship_id:0{self.maxlen_friendshipId_episodeNumber[0]}d}'
                + f'-{ep_number:0{self.maxlen_friendshipId_episodeNumber[1]}d} {title}'
                + '.txt'
            )

        def title_of(lang: str) -> str:
            return reader.get_adv_title(adv_id, lang)

        def synopsis_of(lang: str) -> str | None:
            return None  # 羁绊话主表无简介字段

        await self.write_script(
            adv_id, script, r'(\d+-\d+) ', path_of, title_of, synopsis_of, langs,
            folder_regs=(r'(\d+)',),
        )


class Home_talk_getter(Bdon_getter):
    def __init__(
        self,
        reader: Story_reader,
        save_dir: str = '.',
        assets_save_dir: str = '.',
        online: bool = True,
        save_assets: bool = True,
        parse: bool = True,
        missing_download: bool = True,
        maxlen_spotId: int = 5,
        compress_assets: bool = False,
        force_master_online: bool = False,
        lang_dir: dict[str, str] | None = None,
        **args,
    ) -> None:
        util.warn_extra_args(self, args)
        super().__init__(
            reader,
            os.path.join(save_dir, 'story_{lang}', 'home'),
            assets_save_dir,
            online,
            save_assets,
            parse,
            missing_download,
            compress_assets,
            force_master_online,
            lang_dir=lang_dir,
        )
        self.maxlen_spotId = maxlen_spotId

    def tell_ids(self) -> list[int]:
        # 入口 id = HomeSpot._id：一个 spot 一个合并文件（场景开场 + 全部点触对话）
        return sorted(self.reader.home_spots)

    async def get(self, spot_id: int, langs: Sequence[tuple[str, str]] | None = None) -> None:
        reader = self.reader
        if langs is None:
            langs = SIDE_LANGS[reader.side]
        spot = reader.home_spots[spot_id]

        # 该 spot 的全部脚本：场景开场在前，点触对话按 TapTalk._id 升序
        segments: list[tuple[int, dict[str, Any] | None]] = []
        if spot.get('advId'):
            segments.append((spot['advId'], None))
        segments.extend(
            (episode['advId'], episode)
            for tid, episode in sorted(self.reader.home_talk_episodes.items())
            if episode['spotId'] == spot_id
        )
        if not segments:
            logging.info(f'home spot {spot_id} has no scripts.')
            return

        fetched = await asyncio.gather(
            *[
                self.fetch_script(reader.advs[adv_id]['advEpisodeAsset'])
                for adv_id, _ in segments
            ]
        )

        if not self.parse:
            # 同 write_script：只检查 episode，text/video 表可能 skip_read
            if not util.judge_need_skip(*(fetch[0] for fetch in fetched)):
                await asyncio.gather(
                    *[
                        reader.media_map_if_needed(adv_id, episode_json, video_json)
                        for (adv_id, _), (episode_json, _, video_json) in zip(segments, fetched)
                    ]
                )
            logging.info(f'fetch bdon home spot {spot_id} done (assets only).')
            return

        # 多 asset 合并写一个文件：任一分段网络抓取失败（'ERROR: ...'）即整个 spot
        # 跳过不写；offline+missing（'Missing asset'）不算失败，照常写入占位正文，
        # 语义与 pjsk/bang 的 util.judge_need_skip 一致
        if util.judge_need_skip(*(result for fetch in fetched for result in fetch)):
            logging.warning(f'skip bdon home spot {spot_id} (fetch failed).')
            return

        def segment_title(adv_id: int, episode: dict[str, Any] | None, lang: str) -> str:
            title = reader.get_adv_title(adv_id, lang)
            if title:
                return title
            if episode is not None and episode.get('characterId'):
                return reader.get_chara_name(episode['characterId'], lang)
            return reader.get_master_text(spot.get('advNameTextId'), lang) or ''

        media_maps = await asyncio.gather(
            *[
                reader.media_map_if_needed(adv_id, episode_json, video_json)
                for (adv_id, _), (episode_json, _, video_json) in zip(segments, fetched)
            ]
        )

        for lang, mark_lang in langs:
            parts = []
            for i, (
                (adv_id, episode),
                (episode_json, text_json, video_json),
                media_map,
            ) in enumerate(zip(segments, fetched, media_maps), 1):
                title = segment_title(adv_id, episode, lang)
                script = reader.advs[adv_id]['advEpisodeAsset']
                head = f'{i} {adv_id}:{script} {title}'.strip()
                text = reader.read_script(
                    episode_json, text_json, video_json, lang, mark_lang,
                    adv_id, media_map,
                )
                parts.append(f'{head}\n\n{text}\n')

            spot_name = reader.get_master_text(spot.get('nameTextId'), lang)
            # 文件名 = MasterHomeSpot._id + spot 名（master 原值，5 位补零保证排序）
            file_name = (
                util.valid_filename(
                    f'{spot_id:0{self.maxlen_spotId}d} {spot_name}', False
                )
                if spot_name
                else f'spot_{spot_id:0{self.maxlen_spotId}d}'
            )
            file_path = os.path.join(
                self.format_dir(lang), file_name + '.txt'
            )
            os.makedirs(self.format_dir(lang), exist_ok=True)
            # spot 名缺失时文件名为 spot_<id>（数字不在行首），正则须兼容两种形态
            util.remove_olds_or_rename_old(file_path, r'(?:spot_)?(\d+)')
            with open(file_path, 'w', encoding='utf8') as f:
                f.write('\n\n'.join(parts))

        logging.info(f'get bdon home spot {spot_id} done.')


class Live_result_story_getter(Bdon_getter):
    def __init__(
        self,
        reader: Story_reader,
        save_dir: str = '.',
        assets_save_dir: str = '.',
        online: bool = True,
        save_assets: bool = True,
        parse: bool = True,
        missing_download: bool = True,
        maxlen_episodeId: int = 3,
        compress_assets: bool = False,
        force_master_online: bool = False,
        lang_dir: dict[str, str] | None = None,
        **args,
    ) -> None:
        util.warn_extra_args(self, args)
        super().__init__(
            reader,
            os.path.join(save_dir, 'story_{lang}', 'live_result'),
            assets_save_dir,
            online,
            save_assets,
            parse,
            missing_download,
            compress_assets,
            force_master_online,
            lang_dir=lang_dir,
        )
        self.maxlen_episodeId = maxlen_episodeId

    def tell_ids(self) -> list[int]:
        return sorted(self.reader.live_result_episodes)  # MasterStoryLiveResultEpisode._id

    async def get(self, episode_id: int, langs: Sequence[tuple[str, str]] | None = None) -> None:
        reader = self.reader
        episode = reader.live_result_episodes[episode_id]
        adv_id: int = episode['advId']
        script: str = reader.advs[adv_id]['advEpisodeAsset']
        chara_ids = episode.get('characterIds') or []

        def title_of(lang: str) -> str:
            title = reader.get_adv_title(adv_id, lang)
            if title:
                return title
            # 无标题时用出场角色名兜底
            sep = '、' if lang in ('cn', 'tw') else ', '
            return sep.join(reader.get_chara_name(cid, lang) for cid in chara_ids)

        def path_of(lang: str) -> str:
            return os.path.join(
                self.format_dir(lang), filename(lang)
            )

        def filename(lang: str) -> str:
            title = title_of(lang)
            return util.valid_filename(
                f'{episode_id:0{self.maxlen_episodeId}d} {title}'.strip() + '.txt'
            )

        def synopsis_of(lang: str) -> str | None:
            return None

        await self.write_script(adv_id, script, r'(\d+)', path_of, title_of, synopsis_of, langs)


class Tutorial_story_getter(Bdon_getter):
    def __init__(
        self,
        reader: Story_reader,
        save_dir: str = '.',
        assets_save_dir: str = '.',
        online: bool = True,
        save_assets: bool = True,
        parse: bool = True,
        missing_download: bool = True,
        compress_assets: bool = False,
        force_master_online: bool = False,
        lang_dir: dict[str, str] | None = None,
        **args,
    ) -> None:
        util.warn_extra_args(self, args)
        super().__init__(
            reader,
            os.path.join(save_dir, 'story_{lang}', 'tutorial'),
            assets_save_dir,
            online,
            save_assets,
            parse,
            missing_download,
            compress_assets,
            force_master_online,
            lang_dir=lang_dir,
        )

    def tell_ids(self) -> list[int]:
        # 教程本不被任何剧情主表引用，仅能按脚本名前缀识别；入口 id 只能是 MasterAdv._id
        return sorted(
            adv_id
            for adv_id, adv in self.reader.advs.items()
            if adv_id not in self.reader.referenced_advs
            and str(adv.get('advEpisodeAsset', '')).lower().startswith(
                'adv_script_tutorial_'
            )
        )

    async def get(self, adv_id: int, langs: Sequence[tuple[str, str]] | None = None) -> None:
        reader = self.reader
        script: str = reader.advs[adv_id]['advEpisodeAsset']

        def path_of(lang: str) -> str:
            return os.path.join(self.format_dir(lang), filename(lang))

        def filename(lang: str) -> str:
            title = reader.get_adv_title(adv_id, lang)
            return util.valid_filename(f'{adv_id} {title}'.strip() + '.txt')

        def title_of(lang: str) -> str:
            return reader.get_adv_title(adv_id, lang)

        def synopsis_of(lang: str) -> str | None:
            return None

        await self.write_script(adv_id, script, r'(\d+)', path_of, title_of, synopsis_of, langs)


class Getters_type(TypedDict):
    reader: Story_reader
    band_getter: Band_story_getter
    special_getter: Special_story_getter
    friendship_getter: Friendship_story_getter
    home_getter: Home_talk_getter
    live_result_getter: Live_result_story_getter
    tutorial_getter: Tutorial_story_getter


class Run:
    '''一套 getter 的创建与初始化，供 action 与本地 main 复用。'''

    @staticmethod
    def create_getters(
        save_dir: str = '.',
        assets_save_dir: str = '.',
        args: dict[str, Any] | None = None,
        side: str = 'en',
        lang_dir: dict[str, str] | None = None,
    ) -> Getters_type:
        args = {**(args or {}), 'save_dir': save_dir, 'assets_save_dir': assets_save_dir}

        reader = Story_reader(side=side, **args)

        return {
            'reader': reader,
            'band_getter': Band_story_getter(reader, lang_dir=lang_dir, **args),
            'special_getter': Special_story_getter(reader, lang_dir=lang_dir, **args),
            'friendship_getter': Friendship_story_getter(reader, lang_dir=lang_dir, **args),
            'home_getter': Home_talk_getter(reader, lang_dir=lang_dir, **args),
            'live_result_getter': Live_result_story_getter(reader, lang_dir=lang_dir, **args),
            'tutorial_getter': Tutorial_story_getter(reader, lang_dir=lang_dir, **args),
        }

    @staticmethod
    async def init_getters(
        getters: Getters_type,
        session: ClientSession,
        init_names: Iterable[str] | None = None,
    ) -> None:
        '''
        reader 最先 init：getter 使用的 master 数据（如 story_episodes / advs）
        由 reader 的 init 赋值；其余 getter 并发 init。
        init_names 为 None 时 init 除 reader 外的全部 getter。
        '''
        await getters['reader'].init(session)

        if init_names is None:
            init_names = tuple(name for name in getters.keys() if name != 'reader')

        await asyncio.gather(
            *[getters[name].init(session) for name in init_names]  # type: ignore[literal-required]
        )


async def main():

    logging.basicConfig(level=logging.INFO)

    net_connect_limit = 20

    online = False

    side_getters = {
        side: Run.create_getters(args={'online': online}, side=side) for side in SIDES
    }

    async with ClientSession(
        trust_env=True, connector=TCPConnector(limit=net_connect_limit)
    ) as session:
        await asyncio.gather(
            *[Run.init_getters(getters, session) for getters in side_getters.values()]
        )

        tasks = []

        # 每类各抓少量各自 master 的 id，检测各功能可运行（国际服面）：
        # 正篇两乐队（mujica 含聊天气泡）+ 番外 + 视角（覆盖文件名各分支）、羁绊、首页点触、演出后、教程
        intl = side_getters['en']
        tasks.append(intl['band_getter'].get(101))  # 10000 MyGO 正篇
        tasks.append(intl['band_getter'].get(201))  # 10020 Ave Mujica 正篇（聊天气泡）
        tasks.append(intl['band_getter'].get(121))  # 10100 番外
        tasks.append(intl['band_getter'].get(124))  # 10434 视角
        tasks.append(intl['friendship_getter'].get(1))  # 10459 灯×爱音
        tasks.append(intl['home_getter'].get(10001))  # 首页点触
        tasks.append(intl['live_result_getter'].get(1))  # 10109 演出后
        tasks.append(intl['tutorial_getter'].get(10609))  # 教程（无主表，入口为 advId）

        # 两种日语来源并存，便于对比：
        # story_en-jp = 国际服面的日语列（en-jp 已在 SIDE_LANGS['en'] 中默认启用）
        # story_jp    = 日服面（/jp/master + ja 段剧本表），CI 不用
        tasks.append(side_getters['jp']['band_getter'].get(101))

        await asyncio.gather(*tasks)


if __name__ == '__main__':
    asyncio.run(main())
