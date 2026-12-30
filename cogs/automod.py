"""自動モデレーション (自動処罰) 機能。

検知対象:
  - NG ワード (ギルドごとのリスト、正規化して部分一致)
  - スパム (短時間の連投 / 同一内容の繰り返し、判定はメモリ上のみ)
  - メンション乱用 (ユーザー+ロールのメンション数がしきい値以上)
  - 長文投稿 (文字数が上限を超えた発言、既定1000文字、0で無効化可能)
  - Discord 招待リンク (設定で無効化可能)
  - 新規メンバーのリンク投稿 (参加から設定日数の間は http(s) リンク不可)

新規発言だけでなく、編集された発言も本文が変わっていれば再判定する
(クリーンな発言を後から NG ワード等に書き換える回避を塞ぐ。ただし編集は
スパムの連投・繰り返し判定には数えない)。

違反すると違反履歴 (DB) に記録し、通常は発言を削除したうえで、直近30日の
違反回数に応じて段階的に処罰する: 10回目まで=警告のみ、11回目=タイムアウト10分、
12回目=キック、13回目以降=BAN。サーバーオーナー・管理者・manage_messages
権限持ちも検知対象だが、処罰は常に警告のみで発言は削除しない。
対象外チャンネルでは検知しない。

実際に処罰を適用できた場合は、処罰ログとは別に、設定した専用チャンネルへ
固定デザインの Embed でお知らせも投稿できる。既定ではタイムアウト以上の
処罰だけを対象にする。

モデレーターが手動で処罰する /mod コマンド (warn / timeout / kick / ban /
unban / pardon) もこの cog にある。手動処罰は自動処罰と同じ違反履歴テーブルに
記録されるため、/automod history に表示され、自動処罰のエスカレーション
回数にも数えられる。ログ・お知らせ・DM も同じ経路を使う。pardon は直近の
処罰1件を取り消す (履歴1件削除と、必要ならタイムアウト解除)。

自動モデレーション自体は既定では無効。設定を済ませてから
/automod toggle で有効化する (/mod は自動モデレーションの有効/無効に
かかわらず使える)。
"""
import datetime
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from app import settings
from app.db import db
from app.ui import COLOR_DANGER, COLOR_SUCCESS, COLOR_WARN, reply_error
from cogs.giveaway import parse_duration
from cogs.leveling import content_hash, normalize_content

# スパム判定のパラメータ (バッファはメモリ上のみ、再起動で消える)
FLOOD_COUNT = 5
FLOOD_WINDOW_SECONDS = 10.0
REPEAT_COUNT = 3
REPEAT_WINDOW_SECONDS = 60.0
BUFFER_WINDOW_SECONDS = REPEAT_WINDOW_SECONDS

# エスカレーションのパラメータ
INFRACTION_WINDOW_SECONDS = 30 * 24 * 3600  # 直近30日の違反で数える
BURST_SUPPRESS_SECONDS = 60.0  # 記録後この間は追加で記録しない
TIMEOUT_MINUTES = 10

NGWORD_MAX_LENGTH = 50
MENTION_LIMIT_MAX = settings.MENTION_LIMIT_HARD_MAX
LONG_MESSAGE_LIMIT_MAX = settings.LONG_MESSAGE_LIMIT_HARD_MAX
LONG_MESSAGE_LIMIT_MIN = 100
LINK_RESTRICT_DAYS_MAX = settings.LINK_RESTRICT_DAYS_HARD_MAX

REASON_LABELS = {
    "ngword": "NGワード",
    "flood": "スパム（連投）",
    "repeat": "スパム（同一内容の繰り返し）",
    "mention": "メンション乱用",
    "invite": "招待リンク",
    "new_member_link": "新規メンバーのリンク制限",
    "long_message": "長文投稿",
    "manual_warn": "手動警告",
    "manual_timeout": "手動タイムアウト",
    "manual_kick": "手動キック",
    "manual_ban": "手動BAN",
}

# 手動処罰 (/mod) のパラメータ
MANUAL_REASON_KEYS = {
    "warn": "manual_warn",
    "timeout": "manual_timeout",
    "kick": "manual_kick",
    "ban": "manual_ban",
}
MOD_REASON_MAX_LENGTH = 200
MOD_TIMEOUT_MIN_SECONDS = 60  # 1分
MOD_TIMEOUT_MAX_SECONDS = 28 * 24 * 3600  # Discord のタイムアウト上限 28日
MOD_BAN_DELETE_DAYS_MAX = 7

PUNISHMENT_LABELS = {
    "warn": "警告",
    "timeout": f"タイムアウト（{TIMEOUT_MINUTES}分）",
    "kick": "キック",
    "ban": "BAN",
}

# 処罰レベルの軽い順 (お知らせ対象の下限判定に使う)
PUNISHMENT_ORDER = {
    "warn": 0,
    "timeout": 1,
    "kick": 2,
    "ban": 3,
}

ANNOUNCE_MIN_LABELS = {
    "warn": "警告から",
    "timeout": "タイムアウト以上",
    "kick": "キック以上",
    "ban": "BANのみ",
}

# お知らせ Embed の重大度カラー (warn と ban は専用の色を使う)
COLOR_ANNOUNCE_WARN = discord.Color.yellow()
COLOR_ANNOUNCE_BAN = discord.Color.dark_red()

ANNOUNCE_COLORS = {
    "warn": COLOR_ANNOUNCE_WARN,
    "timeout": COLOR_WARN,
    "kick": COLOR_DANGER,
    "ban": COLOR_ANNOUNCE_BAN,
}

ANNOUNCE_TITLE = "⚠️ 処罰のお知らせ"
ANNOUNCE_FOOTER = "ルール遵守にご協力ください。"

# 招待リンクのパターン (スラッシュまで含む形だけを対象にする)
INVITE_PATTERNS = (
    (re.compile(r"discord\.gg/", re.IGNORECASE), "discord.gg"),
    (re.compile(r"discord\.com/invite/", re.IGNORECASE), "discord.com/invite"),
    (
        re.compile(r"discordapp\.com/invite/", re.IGNORECASE),
        "discordapp.com/invite",
    ),
)
INVITE_REGEX = re.compile(
    r"(?:discord\.gg|discord\.com/invite|discordapp\.com/invite)/",
    re.IGNORECASE,
)

# http(s) リンクの検知 (スキーム付き URL のみ。ベアドメインは対象外)
LINK_REGEX = re.compile(r"https?://", re.IGNORECASE)


def punishment_for_count(count: int) -> str:
    """直近30日の違反回数 (今回を含む) に対する処罰キー。

    10回目までは警告のみで許容し、11回目から処罰が重くなる。
    """
    if count <= 10:
        return "warn"
    if count == 11:
        return "timeout"
    if count == 12:
        return "kick"
    return "ban"


def effective_punishment(punishment, privileged) -> str:
    """特権メンバー向けに処罰を警告へ上限化する純粋関数。

    サーバーオーナー・管理者・manage_messages 権限持ちは、違反回数に
    かかわらず常に警告のみとする。通常メンバーは渡された処罰をそのまま
    返す。
    """
    return "warn" if privileged else punishment


def manual_target_error(
    executor_id,
    target_id,
    bot_id,
    owner_id,
    executor_top_role_position,
    target_top_role_position,
):
    """手動処罰の対象として問題があればエラーメッセージを返す純粋関数。

    自分自身・Bot・サーバーオーナーは対象にできない。実行者と同等
    以上のロールを持つメンバーも対象にできないが、実行者がサーバー
    オーナーの場合はロール階層チェックを免除する。問題なければ None。
    """
    if target_id == executor_id:
        return "自分自身を処罰することはできません。"
    if target_id == bot_id:
        return "Bot を処罰することはできません。"
    if target_id == owner_id:
        return "サーバーオーナーを処罰することはできません。"
    if executor_id == owner_id:
        return None
    if target_top_role_position >= executor_top_role_position:
        return "自分と同等以上のロールを持つメンバーは処罰できません。"
    return None


def validate_mod_timeout_seconds(seconds):
    """手動タイムアウトの期間 (秒) を検証する純粋関数。

    seconds は parse_duration の戻り値 (解釈できなければ None)。
    Discord の仕様に合わせ 1分〜28日だけを受け付ける。問題なければ
    None、あればエラーメッセージを返す。
    """
    if seconds is None:
        return (
            "期間は `10m` `2h` `1d` のような形式（1分〜28日）で"
            "指定してください。"
        )
    if seconds < MOD_TIMEOUT_MIN_SECONDS:
        return "タイムアウト期間は1分以上で指定してください。"
    if seconds > MOD_TIMEOUT_MAX_SECONDS:
        return "タイムアウト期間は最大28日までです。"
    return None


def parse_mod_reason(reason):
    """手動処罰の理由テキストを整える純粋関数。

    (詳細テキスト, エラーメッセージ) のタプルを返す。未指定・空白のみ
    の場合は詳細が「理由未指定」になる。上限文字数を超えたら
    詳細が None でエラーメッセージが返る。
    """
    text = (reason or "").strip()
    if not text:
        return "理由未指定", None
    if len(text) > MOD_REASON_MAX_LENGTH:
        return None, (
            f"理由は {MOD_REASON_MAX_LENGTH} 文字以内で指定してください。"
        )
    return text, None


def should_lift_timeout(punishment, timed_out_until, now) -> bool:
    """処罰取り消しでタイムアウト解除も行うべきかの純粋判定。

    取り消した記録がタイムアウトで、対象が現在もタイムアウト中
    (timed_out_until が now より未来) の場合だけ True を返す。
    timed_out_until / now は aware datetime を想定する。
    """
    if punishment != "timeout":
        return False
    if timed_out_until is None:
        return False
    return timed_out_until > now


def format_duration_ja(seconds) -> str:
    """秒数を「2時間」「1時間30分」「3日」のような日本語表記にする。"""
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days}日")
    if hours:
        parts.append(f"{hours}時間")
    if minutes:
        parts.append(f"{minutes}分")
    if seconds or not parts:
        parts.append(f"{seconds}秒")
    return "".join(parts)


def manual_punishment_label(punishment, duration_seconds=None) -> str:
    """手動処罰の表示ラベル。タイムアウトは実際の期間を含める。

    PUNISHMENT_LABELS のタイムアウトは自動処罰の固定10分を前提に
    しているため、手動タイムアウトでは指定期間で言い換える。
    """
    if punishment == "timeout" and duration_seconds is not None:
        return f"タイムアウト（{format_duration_ja(duration_seconds)}）"
    return PUNISHMENT_LABELS.get(punishment, str(punishment))


_USER_ID_RE = re.compile(r"^<@!?([0-9]+)>$")


def parse_user_id(text):
    """ユーザーID文字列を int にする純粋関数。解釈できなければ None。

    数字だけの文字列と、メンション形式 (<@123> / <@!123>) を受け付ける。
    BAN 解除のように対象がサーバーメンバーでない場合に使う。
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    match = _USER_ID_RE.fullmatch(stripped)
    if match is not None:
        stripped = match.group(1)
    if not stripped.isdigit():
        return None
    user_id = int(stripped)
    return user_id if user_id > 0 else None


def announce_embed_spec(
    member_mention,
    member_name,
    member_id,
    punishment,
    reason,
    detail,
    count,
    actor="システム / AutoMod",
    punishment_label=None,
) -> dict:
    """処罰お知らせ Embed の内容を決める純粋関数。

    discord.Embed に依存しない dict で返すことで、タイトル・色・
    フィールド (名前、値、inline の順序)・フッターをそのまま
    テストできるようにする。理由の詳細はコードブロックを使わず、
    理由ラベルの後ろに括弧で続ける通常テキストにする。

    actor は「発動」欄の表示で、自動処罰のデフォルトは
    「システム / AutoMod」。手動処罰では実行者を表示する。
    punishment_label を渡すと「処罰」欄の文言を差し替える
    (手動タイムアウトの実際の期間表示用)。
    """
    reason_text = REASON_LABELS.get(reason, str(reason))
    if detail:
        reason_text += f"（{detail}）"
    color = ANNOUNCE_COLORS.get(punishment, COLOR_WARN)
    return {
        "title": ANNOUNCE_TITLE,
        "color": color.value,
        "fields": [
            (
                "対象",
                f"{member_mention} ({member_name})\nID: {member_id}",
                False,
            ),
            (
                "処罰",
                punishment_label
                or PUNISHMENT_LABELS.get(punishment, str(punishment)),
                False,
            ),
            ("理由", reason_text, False),
            ("違反回数（直近30日）", f"{count} 回", True),
            ("発動", actor, True),
        ],
        "footer": ANNOUNCE_FOOTER,
    }


def should_announce(punishment, min_punishment) -> bool:
    """処罰がお知らせ対象の下限以上かどうかを判定する純粋関数。

    下限が未設定・不正な場合は、設定側のデフォルトと同じ timeout
    として扱う。不明な処罰はお知らせしない。
    """
    if punishment not in PUNISHMENT_ORDER:
        return False
    minimum = PUNISHMENT_ORDER.get(
        min_punishment, PUNISHMENT_ORDER[settings.DEFAULT_AUTOMOD_ANNOUNCE_MIN]
    )
    return PUNISHMENT_ORDER[punishment] >= minimum


def spam_reason(events, now: float):
    """スパム判定。events は (timestamp, content_hash) の列 (古い順)。

    理由キー: 'flood' (FLOOD_WINDOW_SECONDS 秒以内に FLOOD_COUNT 件以上) /
    'repeat' (最新発言と同一ハッシュが REPEAT_WINDOW_SECONDS 秒以内に
    REPEAT_COUNT 件以上)。どちらでもなければ None。
    """
    events = list(events or [])
    if not events:
        return None
    flood_hits = sum(
        1 for ts, _ in events if now - ts <= FLOOD_WINDOW_SECONDS
    )
    if flood_hits >= FLOOD_COUNT:
        return "flood"
    latest_hash = events[-1][1]
    repeat_hits = sum(
        1
        for ts, hashed in events
        if hashed == latest_hash and now - ts <= REPEAT_WINDOW_SECONDS
    )
    if repeat_hits >= REPEAT_COUNT:
        return "repeat"
    return None


def find_ngword(content, ngwords):
    """本文に含まれる NG ワードを返す (なければ None)。

    本文・ワードとも cogs.leveling の正規化 (空白畳み込み+小文字化) を
    かけてから部分一致で判定する。戻り値は登録されているワードそのもの。
    """
    normalized = normalize_content(content)
    if not normalized:
        return None
    for word in ngwords or []:
        normalized_word = normalize_content(word)
        if normalized_word and normalized_word in normalized:
            return word
    return None


def find_invite(content):
    """招待リンクがあればドメインパターン名を返す (なければ None)。

    URL そのものではなく 'discord.gg' のようなパターン名だけを返すので、
    ログに実際の招待コードを含めずに済む。
    """
    text = content or ""
    for pattern, label in INVITE_PATTERNS:
        if pattern.search(text):
            return label
    return None


def contains_link(content) -> bool:
    """本文に http:// または https:// のリンクが含まれるか (大文字小文字不問)。

    スキームなしのベアドメイン (example.com など) はリンクとみなさない。
    """
    return bool(LINK_REGEX.search(content or ""))


def is_link_restricted(joined_at, now, days) -> bool:
    """参加から days 日以内ならリンク制限の対象かどうか。

    days が 0 以下なら制限自体が無効。joined_at が None (参加日時不明)
    の場合は処罰しない (フェイルオープン)。ちょうど days 日経過した
    時点で制限は解ける。
    """
    if days is None or days <= 0:
        return False
    if joined_at is None:
        return False
    return now - joined_at < datetime.timedelta(days=days)


def link_restriction_violation(content, joined_at, now, days,
                               allow_links=False):
    """新規メンバーのリンク制限の違反判定。(理由キー, 詳細) か None を返す。

    allow_links が True (宣伝許可チャンネル) の場合は検知しない。
    詳細は DM・ログ向けに「参加から何日間はリンク不可」である旨を含める。
    """
    if allow_links:
        return None
    if not contains_link(content):
        return None
    if not is_link_restricted(joined_at, now, days):
        return None
    return (
        "new_member_link",
        f"サーバー参加から{days}日間はリンクを投稿できません",
    )


def content_violation(content, ngwords, mention_total, mention_limit,
                      invites_enabled, allow_invites=False,
                      long_message_limit=0):
    """本文ベースの違反判定。(理由キー, 詳細) か None を返す。

    スパム判定はバッファが要るので spam_reason 側で別に行う。
    詳細はログ表示用 (招待リンクはパターン名のみ、URL は含めない)。
    allow_invites が True (宣伝許可チャンネル) の場合は招待リンクだけ
    検知をスキップし、NGワードとメンションは通常どおり判定する。
    長文判定は最後に行い、より具体的な違反 (NGワード等) を優先する。
    long_message_limit が 0 の場合は長文検知をしない。
    """
    word = find_ngword(content, ngwords)
    if word is not None:
        return "ngword", word
    if invites_enabled and not allow_invites:
        invite = find_invite(content)
        if invite is not None:
            return "invite", invite
    if mention_limit > 0 and mention_total >= mention_limit:
        return "mention", f"{mention_total}件のメンション"
    if long_message_limit > 0 and len(content) > long_message_limit:
        return (
            "long_message",
            f"{len(content)}文字（上限{long_message_limit}文字）",
        )
    return None


def edit_needs_check(before_content, after_content) -> bool:
    """編集イベントを検知対象にすべきか判定する純粋関数。

    Embed の展開など本文が変わらない更新では何もしない。本文が
    変わった編集だけを再判定する (クリーンな発言を後から NG ワード
    等に書き換える回避を塞ぐ)。
    """
    return (before_content or "") != (after_content or "")


class AutoModCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (guild_id, user_id) -> [(timestamp, content_hash)] (古い順)
        self._spam_buffers: dict = {}
        # (guild_id, user_id) -> 最後に違反を記録した時刻
        self._last_infraction_at: dict = {}

    # ---------- 検知と処罰 ----------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        await self._check_message(message, is_edit=False)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message,
                              after: discord.Message):
        # Embed の展開など本文不変の更新は対象外。本文が変わった
        # 編集だけ、新規発言と同じパイプラインで再判定する。
        if not edit_needs_check(before.content, after.content):
            return
        await self._check_message(after, is_edit=True)

    async def _check_message(self, message: discord.Message, is_edit: bool):
        """発言 (新規・編集共通) の違反判定と処罰を行う。

        is_edit が True の場合は本文ベースの検知のみ行い、スパムの
        連投・繰り返し判定のバッファには編集を数えない。
        """
        if message.author.bot or message.guild is None:
            return
        guild = message.guild
        member = message.author
        if not isinstance(member, discord.Member):
            return
        if not settings.get_automod_enabled(guild.id):
            return
        # 特権メンバーも検知するが、処罰は警告のみに上限化する。
        # 対象外チャンネルだけは全員分を完全に免除する。
        permissions = member.guild_permissions
        privileged = (
            member.id == guild.owner_id
            or permissions.administrator
            or permissions.manage_messages
        )
        if message.channel.id in settings.get_automod_exempt_channel_ids(
            guild.id
        ):
            return

        now = time.time()
        content = message.content or ""

        # スパムバッファを更新 (ウィンドウ外の古いイベントは捨てる)。
        # 編集は新規投稿ではないのでバッファには数えない。
        key = (guild.id, member.id)
        buffer = (
            self._spam_buffers.get(key, [])
            if is_edit
            else self._spam_buffers.setdefault(key, [])
        )
        if not is_edit:
            buffer.append((now, content_hash(content)))
            cutoff = now - BUFFER_WINDOW_SECONDS
            buffer[:] = [event for event in buffer if event[0] >= cutoff]

        mention_total = len(message.mentions) + len(message.role_mentions)
        allow_invites = message.channel.id in (
            settings.get_automod_ad_channel_ids(guild.id)
        )
        violation = content_violation(
            content,
            settings.get_automod_ngwords(guild.id),
            mention_total,
            settings.get_automod_mention_limit(guild.id),
            settings.get_automod_invites_enabled(guild.id),
            allow_invites=allow_invites,
            long_message_limit=settings.get_automod_long_message_limit(
                guild.id
            ),
        )
        if violation is None:
            # 新規メンバーのリンク制限 (宣伝許可チャンネルでは検知しない)
            violation = link_restriction_violation(
                content,
                member.joined_at,
                discord.utils.utcnow(),
                settings.get_automod_link_restrict_days(guild.id),
                allow_links=allow_invites,
            )
        if violation is None and not is_edit:
            reason = spam_reason(buffer, now)
            if reason is not None:
                violation = (reason, REASON_LABELS[reason])
        if violation is None:
            return
        reason, detail = violation
        if is_edit:
            # ログ・DM・履歴で編集経由の違反だと分かるようにする
            detail = f"{detail}（編集）" if detail else "（編集）"

        # バースト抑制: 記録直後は追加記録しない。通常メンバーは削除だけ
        # 行い、特権メンバーは発言を削除しない
        # (1回の連投で処罰が何段も進まないようにする)
        last = self._last_infraction_at.get(key, 0.0)
        if now - last < BURST_SUPPRESS_SECONDS:
            if not privileged:
                await self._delete_quietly(message)
            return

        self._last_infraction_at[key] = now
        self._spam_buffers.pop(key, None)
        if not privileged:
            await self._delete_quietly(message)

        count = (
            db.count_infractions(
                guild.id, member.id, now - INFRACTION_WINDOW_SECONDS
            )
            + 1
        )
        punishment = effective_punishment(
            punishment_for_count(count), privileged
        )
        db.add_infraction(guild.id, member.id, reason, detail, punishment, now)
        applied, note = await self._apply_punishment(member, reason, punishment)
        await self._send_log(
            guild, member, reason, detail, punishment, count, applied, note
        )
        await self._send_announce(
            guild, member, reason, detail, punishment, count, applied
        )
        await self._send_dm(guild, member, reason, detail, punishment)

    @staticmethod
    async def _delete_quietly(message: discord.Message):
        try:
            await message.delete()
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass

    async def _apply_punishment(
        self,
        member: discord.Member,
        reason: str,
        punishment: str,
        *,
        duration_seconds=None,
        delete_message_seconds=0,
        audit_reason=None,
    ):
        """処罰を実行し (適用できたか, 備考) を返す。失敗しても例外を出さない。

        duration_seconds は手動タイムアウトの期間指定用で、省略時は
        自動処罰の固定 TIMEOUT_MINUTES 分。delete_message_seconds は
        手動 BAN のメッセージ削除範囲用。audit_reason 省略時は自動処罰
        として監査ログに残す。
        """
        if punishment == "warn":
            # 警告は DM とログ通知そのものが処罰の実体
            return True, None
        guild = member.guild
        if member.id == guild.owner_id:
            return False, "サーバーオーナーのため処罰できません"
        me = guild.me
        if me is not None and member.top_role >= me.top_role:
            return False, "Bot と同等以上のロールを持つため処罰できません"
        if audit_reason is None:
            audit_reason = f"自動処罰: {REASON_LABELS.get(reason, reason)}"
        try:
            if punishment == "timeout":
                if duration_seconds is not None:
                    duration = datetime.timedelta(seconds=duration_seconds)
                else:
                    duration = datetime.timedelta(minutes=TIMEOUT_MINUTES)
                await member.timeout(duration, reason=audit_reason)
            elif punishment == "kick":
                await member.kick(reason=audit_reason)
            elif punishment == "ban":
                await member.ban(
                    reason=audit_reason,
                    delete_message_seconds=delete_message_seconds,
                )
        except discord.Forbidden:
            return False, "Bot の権限が不足しています"
        except discord.HTTPException as e:
            return False, f"処罰の適用に失敗しました ({e})"
        return True, None

    async def _send_log(
        self,
        guild,
        member,
        reason,
        detail,
        punishment,
        count,
        applied,
        note,
        *,
        title="🛡️ 自動処罰",
        actor=None,
        punishment_label=None,
    ):
        """処罰ログ Embed を送る。手動処罰では title と actor を差し替える。

        デフォルト引数のままなら自動処罰の従来出力と完全に同じになる。
        actor (実行者メンバー) を渡すと「実行者」欄が追加される。
        punishment_label は手動タイムアウトの実際の期間表示用。
        """
        channel_id = settings.get_automod_log_channel_id(guild.id)
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(
            title=title,
            color=COLOR_DANGER if applied else COLOR_WARN,
        )
        embed.add_field(
            name="対象", value=f"{member.mention} ({member})", inline=False
        )
        if actor is not None:
            embed.add_field(
                name="実行者",
                value=f"{actor.mention} ({actor})",
                inline=False,
            )
        embed.add_field(
            name="理由", value=REASON_LABELS.get(reason, reason), inline=True
        )
        embed.add_field(name="詳細", value=detail or "-", inline=True)
        embed.add_field(
            name="処罰",
            value=(
                punishment_label
                or PUNISHMENT_LABELS.get(punishment, punishment)
            )
            + ("" if applied else "（失敗）"),
            inline=True,
        )
        embed.add_field(
            name="違反回数（直近30日）", value=f"{count} 回", inline=True
        )
        if note:
            embed.add_field(name="備考", value=note, inline=False)
        embed.timestamp = discord.utils.utcnow()
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _send_announce(
        self,
        guild,
        member,
        reason,
        detail,
        punishment,
        count,
        applied,
        *,
        actor="システム / AutoMod",
        punishment_label=None,
    ):
        """処罰ログとは別の専用チャンネルへ、公開用のお知らせを投稿する。

        処罰を実際に適用できた場合だけ投稿し、失敗した処罰は知らせない。
        設定した下限未満の処罰や、送信先が未設定・解決できない場合は
        何もしない。actor と punishment_label は手動処罰の表示差し替え用。
        """
        if not applied:
            return
        if not should_announce(
            punishment, settings.get_automod_announce_min(guild.id)
        ):
            return
        channel_id = settings.get_automod_announce_channel_id(guild.id)
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        spec = announce_embed_spec(
            member.mention,
            str(member),
            member.id,
            punishment,
            reason,
            detail,
            count,
            actor=actor,
            punishment_label=punishment_label,
        )
        embed = discord.Embed(
            title=spec["title"], color=spec["color"]
        )
        for field_name, field_value, field_inline in spec["fields"]:
            embed.add_field(
                name=field_name, value=field_value, inline=field_inline
            )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text=spec["footer"])
        embed.timestamp = discord.utils.utcnow()
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _send_dm(
        self,
        guild,
        member,
        reason,
        detail,
        punishment,
        *,
        manual=False,
        punishment_label=None,
    ):
        """対象者へ処罰の DM を送る。手動処罰では文言を差し替える。

        デフォルト引数のままなら自動処罰の従来文面と完全に同じになる。
        """
        label = punishment_label or PUNISHMENT_LABELS.get(
            punishment, punishment
        )
        source = "モデレーターにより" if manual else "自動モデレーションにより"
        text = (
            f"⚠️ {guild.name} で{source} "
            f"**{label}** "
            "の処罰を受けました。\n"
            f"理由: {REASON_LABELS.get(reason, reason)}"
        )
        if detail:
            text += f"（{detail}）"
        try:
            await member.send(text)
        except (discord.Forbidden, discord.HTTPException):
            pass

    # ---------- /automod グループ (管理者) ----------

    automod_group = app_commands.Group(
        name="automod",
        description="自動モデレーション管理（管理者専用）",
        default_permissions=discord.Permissions(administrator=True),
    )

    def _guard_admin_guild(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            return False
        member = interaction.user
        return (
            isinstance(member, discord.Member)
            and member.guild_permissions.administrator
        )

    async def _reject(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await reply_error(interaction, "このコマンドはサーバー内でのみ使えます。")
        else:
            await reply_error(interaction, "このコマンドは管理者専用です。")

    @automod_group.command(
        name="toggle", description="自動モデレーションの有効/無効を切り替えます"
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def automod_toggle(self, interaction: discord.Interaction):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        gid = interaction.guild.id
        new_value = not settings.get_automod_enabled(gid)
        settings.set_value(gid, settings.AUTOMOD_ENABLED, new_value)
        text = (
            "✅ 自動モデレーションを "
            + ("**有効** にしました。" if new_value else "**無効** にしました。")
        )
        if new_value and not settings.get_automod_log_channel_id(gid):
            text += "\n処罰ログの送信先が未設定です。`/automod log-channel` で設定してください。"
        await interaction.response.send_message(text, ephemeral=True)

    @automod_group.command(
        name="status", description="自動モデレーションの現在の設定を表示します"
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def automod_status(self, interaction: discord.Interaction):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        guild = interaction.guild
        gid = guild.id
        limit = settings.get_automod_mention_limit(gid)
        long_limit = settings.get_automod_long_message_limit(gid)
        log_id = settings.get_automod_log_channel_id(gid)
        log_channel = guild.get_channel(log_id) if log_id else None
        announce_id = settings.get_automod_announce_channel_id(gid)
        announce_channel = (
            guild.get_channel(announce_id) if announce_id else None
        )
        announce_min = settings.get_automod_announce_min(gid)
        lines = [
            f"状態: {'**有効**' if settings.get_automod_enabled(gid) else '**無効**'}",
            f"NGワード: {len(settings.get_automod_ngwords(gid))} 件",
            f"メンション上限: {limit if limit > 0 else '無効（0）'}",
            "長文上限: "
            + (f"上限{long_limit}文字" if long_limit > 0 else "無効（0）"),
            "招待リンク検知: "
            + ("ON" if settings.get_automod_invites_enabled(gid) else "OFF"),
            "新規メンバーのリンク制限: "
            + (
                f"参加から {settings.get_automod_link_restrict_days(gid)} 日間"
                if settings.get_automod_link_restrict_days(gid) > 0
                else "無効（0）"
            ),
            "ログチャンネル: "
            + (log_channel.mention if log_channel else "未設定"),
            "お知らせチャンネル: "
            + (announce_channel.mention if announce_channel else "未設定"),
            "お知らせ対象: "
            + ANNOUNCE_MIN_LABELS.get(announce_min, announce_min),
            "対象外チャンネル: "
            f"{len(settings.get_automod_exempt_channel_ids(gid))} 件",
            "宣伝許可チャンネル: "
            f"{len(settings.get_automod_ad_channel_ids(gid))} 件",
        ]
        await interaction.response.send_message(
            "\n".join(lines), ephemeral=True
        )

    @automod_group.command(
        name="ngword-add", description="NGワードを追加します"
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(word="追加するNGワード")
    async def automod_ngword_add(
        self, interaction: discord.Interaction, word: str
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        gid = interaction.guild.id
        normalized = (word or "").strip().casefold()
        if not normalized:
            await reply_error(interaction, "空のワードは登録できません。")
            return
        if len(normalized) > NGWORD_MAX_LENGTH:
            await reply_error(
                interaction,
                f"NGワードは {NGWORD_MAX_LENGTH} 文字以内で指定してください。",
            )
            return
        words = settings.get_automod_ngwords(gid)
        if normalized in words:
            await reply_error(
                interaction, f"「{normalized}」はすでに登録されています。"
            )
            return
        words.append(normalized)
        settings.set_value(gid, settings.AUTOMOD_NGWORDS, words)
        await interaction.response.send_message(
            f"✅ NGワード「{normalized}」を追加しました（現在 {len(words)} 件）。",
            ephemeral=True,
        )

    @automod_group.command(
        name="ngword-remove", description="NGワードを削除します"
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(word="削除するNGワード")
    async def automod_ngword_remove(
        self, interaction: discord.Interaction, word: str
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        gid = interaction.guild.id
        normalized = (word or "").strip().casefold()
        words = settings.get_automod_ngwords(gid)
        if normalized not in words:
            await reply_error(
                interaction, f"「{normalized}」は登録されていません。"
            )
            return
        words.remove(normalized)
        settings.set_value(gid, settings.AUTOMOD_NGWORDS, words)
        await interaction.response.send_message(
            f"✅ NGワード「{normalized}」を削除しました（現在 {len(words)} 件）。",
            ephemeral=True,
        )

    @automod_group.command(
        name="ngword-list", description="登録中のNGワードを表示します"
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def automod_ngword_list(self, interaction: discord.Interaction):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        gid = interaction.guild.id
        words = settings.get_automod_ngwords(gid)
        if not words:
            await interaction.response.send_message(
                "NGワードは登録されていません。", ephemeral=True
            )
            return
        lines = [f"登録中のNGワード（{len(words)} 件）:"]
        lines += [f"- {word}" for word in words]
        if not settings.automod_ngwords_customized(gid):
            lines.append(
                "（デフォルトのセットを使用中です。追加・削除すると"
                "この内容がこのサーバーのリストとして保存されます）"
            )
        await interaction.response.send_message(
            "\n".join(lines), ephemeral=True
        )

    @automod_group.command(
        name="log-channel", description="処罰ログを送るチャンネルを設定します"
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(channel="処罰ログの送信先チャンネル")
    async def automod_log_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        settings.set_value(
            interaction.guild.id, settings.AUTOMOD_LOG_CHANNEL_ID, channel.id
        )
        await interaction.response.send_message(
            f"✅ 処罰ログの送信先を {channel.mention} に設定しました。",
            ephemeral=True,
        )

    @automod_group.command(
        name="announce-channel",
        description="処罰のお知らせを送る専用チャンネルを設定します",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(channel="処罰のお知らせの送信先チャンネル")
    async def automod_announce_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        settings.set_value(
            interaction.guild.id,
            settings.AUTOMOD_ANNOUNCE_CHANNEL_ID,
            channel.id,
        )
        await interaction.response.send_message(
            f"✅ 処罰のお知らせの送信先を {channel.mention} に設定しました。",
            ephemeral=True,
        )

    @automod_group.command(
        name="announce-min",
        description="お知らせ対象にする最低の処罰レベルを設定します",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(level="お知らせする最低の処罰レベル")
    @app_commands.choices(
        level=[
            app_commands.Choice(name="警告から", value="warn"),
            app_commands.Choice(name="タイムアウト以上", value="timeout"),
            app_commands.Choice(name="キック以上", value="kick"),
            app_commands.Choice(name="BANのみ", value="ban"),
        ]
    )
    async def automod_announce_min(
        self, interaction: discord.Interaction, level: str
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        if level not in PUNISHMENT_ORDER:
            await reply_error(interaction, "処罰レベルの指定が正しくありません。")
            return
        settings.set_value(
            interaction.guild.id, settings.AUTOMOD_ANNOUNCE_MIN, level
        )
        await interaction.response.send_message(
            "✅ 処罰のお知らせ対象を "
            f"**{ANNOUNCE_MIN_LABELS[level]}** に設定しました。",
            ephemeral=True,
        )

    @automod_group.command(
        name="mentions",
        description="メンション乱用のしきい値を設定します（0で検知無効）",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(count="違反になるメンション数（0〜50）")
    async def automod_mentions(
        self, interaction: discord.Interaction, count: int
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        if not (0 <= count <= MENTION_LIMIT_MAX):
            await reply_error(
                interaction,
                f"メンション上限は 0 〜 {MENTION_LIMIT_MAX} で指定してください。",
            )
            return
        settings.set_value(
            interaction.guild.id, settings.AUTOMOD_MENTION_LIMIT, count
        )
        await interaction.response.send_message(
            "✅ メンション上限を "
            + (f"{count} 件に設定しました。" if count > 0 else "0（検知無効）にしました。"),
            ephemeral=True,
        )

    @automod_group.command(
        name="long-message",
        description="長文投稿の文字数上限を設定します（0で検知無効）",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(
        limit=f"違反になる文字数上限（0 または {LONG_MESSAGE_LIMIT_MIN}〜{LONG_MESSAGE_LIMIT_MAX}）"
    )
    async def automod_long_message(
        self, interaction: discord.Interaction, limit: int
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        if not (
            limit == 0
            or LONG_MESSAGE_LIMIT_MIN <= limit <= LONG_MESSAGE_LIMIT_MAX
        ):
            await reply_error(
                interaction,
                "長文上限は 0（検知無効）または "
                f"{LONG_MESSAGE_LIMIT_MIN} 〜 {LONG_MESSAGE_LIMIT_MAX} "
                "で指定してください。",
            )
            return
        settings.set_value(
            interaction.guild.id,
            settings.AUTOMOD_LONG_MESSAGE_LIMIT,
            limit,
        )
        await interaction.response.send_message(
            "✅ 長文上限を "
            + (
                f"上限{limit}文字に設定しました。"
                if limit > 0
                else "0（検知無効）にしました。"
            ),
            ephemeral=True,
        )

    @automod_group.command(
        name="invites", description="招待リンク検知の有効/無効を切り替えます"
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(enabled="招待リンクを検知するか")
    async def automod_invites(
        self, interaction: discord.Interaction, enabled: bool
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        settings.set_value(
            interaction.guild.id, settings.AUTOMOD_INVITES_ENABLED, enabled
        )
        await interaction.response.send_message(
            "✅ 招待リンク検知を "
            + ("**有効** にしました。" if enabled else "**無効** にしました。"),
            ephemeral=True,
        )

    @automod_group.command(
        name="link-restrict",
        description="新規メンバーのリンク制限の日数を設定します（0で無効）",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(days="参加後リンクを制限する日数（0〜90）")
    async def automod_link_restrict(
        self, interaction: discord.Interaction, days: int
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        if not (0 <= days <= LINK_RESTRICT_DAYS_MAX):
            await reply_error(
                interaction,
                f"リンク制限の日数は 0 〜 {LINK_RESTRICT_DAYS_MAX} で指定してください。",
            )
            return
        settings.set_value(
            interaction.guild.id, settings.AUTOMOD_LINK_RESTRICT_DAYS, days
        )
        await interaction.response.send_message(
            "✅ 新規メンバーのリンク制限を "
            + (
                f"参加から {days} 日間に設定しました。"
                if days > 0
                else "無効（0）にしました。"
            ),
            ephemeral=True,
        )

    @automod_group.command(
        name="exempt-channel",
        description="チャンネルの対象外/対象内を切り替えます",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(channel="切り替えるチャンネル")
    async def automod_exempt_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        gid = interaction.guild.id
        ids = settings.get_automod_exempt_channel_ids(gid)
        if channel.id in ids:
            ids.remove(channel.id)
            settings.set_value(gid, settings.AUTOMOD_EXEMPT_CHANNEL_IDS, ids)
            text = f"✅ {channel.mention} を自動モデレーションの**対象に戻しました**。"
        else:
            ids.append(channel.id)
            settings.set_value(gid, settings.AUTOMOD_EXEMPT_CHANNEL_IDS, ids)
            text = f"✅ {channel.mention} を自動モデレーションの**対象外にしました**。"
        await interaction.response.send_message(text, ephemeral=True)

    @automod_group.command(
        name="ad-channel",
        description="チャンネルの宣伝（招待リンク）許可/不許可を切り替えます",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(channel="切り替えるチャンネル")
    async def automod_ad_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        gid = interaction.guild.id
        ids = settings.get_automod_ad_channel_ids(gid)
        if channel.id in ids:
            ids.remove(channel.id)
            settings.set_value(gid, settings.AUTOMOD_AD_CHANNEL_IDS, ids)
            text = f"✅ {channel.mention} の宣伝を**不許可に戻しました**（招待リンク検知が有効になります）。"
        else:
            ids.append(channel.id)
            settings.set_value(gid, settings.AUTOMOD_AD_CHANNEL_IDS, ids)
            text = f"✅ {channel.mention} を**宣伝許可チャンネルにしました**（招待リンクと新規メンバーのリンク制限は検知されません。NGワード・スパム・メンション検知は有効なままです）。"
        await interaction.response.send_message(text, ephemeral=True)

    @automod_group.command(
        name="history", description="メンバーの違反履歴を表示します"
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(member="対象メンバー")
    async def automod_history(
        self, interaction: discord.Interaction, member: discord.Member
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        gid = interaction.guild.id
        now = time.time()
        count = db.count_infractions(
            gid, member.id, now - INFRACTION_WINDOW_SECONDS
        )
        entries = db.recent_infractions(gid, member.id, 5)
        lines = [f"{member.mention} の違反履歴（直近30日: {count} 件）"]
        if entries:
            for entry in entries:
                date = datetime.datetime.fromtimestamp(
                    entry["created_at"]
                ).strftime("%Y-%m-%d %H:%M")
                reason_label = REASON_LABELS.get(
                    entry["reason"], entry["reason"]
                )
                punishment_label = PUNISHMENT_LABELS.get(
                    entry["punishment"], entry["punishment"]
                )
                detail = (
                    f"（{entry['detail']}）" if entry["detail"] else ""
                )
                lines.append(
                    f"・{date} {reason_label}{detail} → {punishment_label}"
                )
        else:
            lines.append("履歴はありません。")
        await interaction.response.send_message(
            "\n".join(lines), ephemeral=True
        )

    @automod_group.command(
        name="reset", description="メンバーの違反履歴をリセットします"
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(member="対象メンバー")
    async def automod_reset(
        self, interaction: discord.Interaction, member: discord.Member
    ):
        if not self._guard_admin_guild(interaction):
            await self._reject(interaction)
            return
        removed = db.clear_infractions(interaction.guild.id, member.id)
        await interaction.response.send_message(
            f"✅ {member.mention} の違反履歴をリセットしました"
            f"（{removed} 件削除）。",
            ephemeral=True,
        )

    # ---------- /mod グループ (手動モデレーション) ----------
    # 自動処罰と同じ違反履歴・ログ・お知らせ・DM の経路を使う。
    # 必要な権限は Discord 標準に合わせ、コマンドごとに異なる。

    mod_group = app_commands.Group(
        name="mod",
        description="手動モデレーション（警告・タイムアウト・キック・BAN）",
    )

    async def _manual_punish(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        punishment: str,
        reason,
        *,
        duration_seconds=None,
        delete_message_days=0,
    ):
        """手動処罰の共通処理: 検証 → 記録 → 適用 → ログ/お知らせ/DM。

        検証 (対象・理由) に失敗した場合は記録せずエラーだけ返す。
        適用に失敗した場合 (Bot の権限・ロール階層不足など) は自動処罰
        と同じく違反履歴と失敗ログが残り、お知らせと DM は送らない。
        特権メンバーでも警告への上限化はせず、ロール階層だけが制限になる。
        """
        guild = interaction.guild
        executor = interaction.user
        if guild is None or not isinstance(executor, discord.Member):
            await reply_error(
                interaction, "このコマンドはサーバー内でのみ使えます。"
            )
            return
        detail, error = parse_mod_reason(reason)
        if error is not None:
            await reply_error(interaction, error)
            return
        error = manual_target_error(
            executor.id,
            member.id,
            self.bot.user.id if self.bot.user is not None else 0,
            guild.owner_id,
            executor.top_role.position,
            member.top_role.position,
        )
        if error is not None:
            await reply_error(interaction, error)
            return

        reason_key = MANUAL_REASON_KEYS[punishment]
        label = manual_punishment_label(punishment, duration_seconds)
        now = time.time()
        count = (
            db.count_infractions(
                guild.id, member.id, now - INFRACTION_WINDOW_SECONDS
            )
            + 1
        )
        db.add_infraction(
            guild.id, member.id, reason_key, detail, punishment, now
        )
        applied, note = await self._apply_punishment(
            member,
            reason_key,
            punishment,
            duration_seconds=duration_seconds,
            delete_message_seconds=delete_message_days * 86400,
            audit_reason=f"手動処罰: {detail}",
        )
        await self._send_log(
            guild,
            member,
            reason_key,
            detail,
            punishment,
            count,
            applied,
            note,
            title="🛡️ 手動処罰",
            actor=executor,
            punishment_label=label,
        )
        await self._send_announce(
            guild,
            member,
            reason_key,
            detail,
            punishment,
            count,
            applied,
            actor=f"{executor.mention}（手動）",
            punishment_label=label,
        )
        if applied:
            await self._send_dm(
                guild,
                member,
                reason_key,
                detail,
                punishment,
                manual=True,
                punishment_label=label,
            )
            await interaction.response.send_message(
                f"✅ {member.mention} に **{label}** を適用しました"
                f"（直近30日の違反: {count} 件）。",
                ephemeral=True,
            )
        else:
            await reply_error(
                interaction,
                f"{member.mention} への **{label}** の適用に失敗しました"
                f"（{note}）。違反履歴には記録済みです。",
            )

    @mod_group.command(
        name="warn", description="メンバーに手動で警告を出します"
    )
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.describe(
        member="対象メンバー",
        reason=f"警告の理由（任意、{MOD_REASON_MAX_LENGTH}文字まで）",
    )
    async def mod_warn(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: str = None,
    ):
        await self._manual_punish(interaction, member, "warn", reason)

    @mod_group.command(
        name="timeout", description="メンバーを手動でタイムアウトします"
    )
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.describe(
        member="対象メンバー",
        duration="期間（例: 10m / 2h / 1d、1分〜28日）",
        reason=f"タイムアウトの理由（任意、{MOD_REASON_MAX_LENGTH}文字まで）",
    )
    async def mod_timeout(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        duration: str,
        reason: str = None,
    ):
        seconds = parse_duration(duration)
        error = validate_mod_timeout_seconds(seconds)
        if error is not None:
            await reply_error(interaction, error)
            return
        await self._manual_punish(
            interaction, member, "timeout", reason, duration_seconds=seconds
        )

    @mod_group.command(
        name="kick", description="メンバーを手動でキックします"
    )
    @app_commands.default_permissions(kick_members=True)
    @app_commands.checks.has_permissions(kick_members=True)
    @app_commands.describe(
        member="対象メンバー",
        reason=f"キックの理由（任意、{MOD_REASON_MAX_LENGTH}文字まで）",
    )
    async def mod_kick(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: str = None,
    ):
        await self._manual_punish(interaction, member, "kick", reason)

    @mod_group.command(name="ban", description="メンバーを手動でBANします")
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.describe(
        member="対象メンバー",
        reason=f"BANの理由（任意、{MOD_REASON_MAX_LENGTH}文字まで）",
        delete_days=f"過去メッセージの削除日数（0〜{MOD_BAN_DELETE_DAYS_MAX}、既定0）",
    )
    async def mod_ban(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: str = None,
        delete_days: int = 0,
    ):
        if not (0 <= delete_days <= MOD_BAN_DELETE_DAYS_MAX):
            await reply_error(
                interaction,
                "メッセージ削除日数は 0 〜 "
                f"{MOD_BAN_DELETE_DAYS_MAX} で指定してください。",
            )
            return
        await self._manual_punish(
            interaction,
            member,
            "ban",
            reason,
            delete_message_days=delete_days,
        )

    @mod_group.command(
        name="unban", description="BANを解除します（ユーザーID指定）"
    )
    @app_commands.default_permissions(ban_members=True)
    @app_commands.checks.has_permissions(ban_members=True)
    @app_commands.describe(
        user_id="BAN解除するユーザーのID",
        reason=f"BAN解除の理由（任意、{MOD_REASON_MAX_LENGTH}文字まで）",
    )
    async def mod_unban(
        self,
        interaction: discord.Interaction,
        user_id: str,
        reason: str = None,
    ):
        guild = interaction.guild
        executor = interaction.user
        if guild is None or not isinstance(executor, discord.Member):
            await reply_error(
                interaction, "このコマンドはサーバー内でのみ使えます。"
            )
            return
        detail, error = parse_mod_reason(reason)
        if error is not None:
            await reply_error(interaction, error)
            return
        target_id = parse_user_id(user_id)
        if target_id is None:
            await reply_error(
                interaction, "ユーザーIDの形式が正しくありません。"
            )
            return
        try:
            ban_entry = await guild.fetch_ban(discord.Object(id=target_id))
        except discord.NotFound:
            await reply_error(
                interaction,
                f"ID {target_id} のユーザーはBANされていません。",
            )
            return
        except discord.Forbidden:
            await reply_error(
                interaction,
                "Bot にBAN権限がないため、BAN状態を確認できませんでした。",
            )
            return
        except discord.HTTPException as e:
            await reply_error(
                interaction, f"BAN状態の確認に失敗しました（{e}）。"
            )
            return
        user = ban_entry.user
        try:
            await guild.unban(user, reason=f"手動BAN解除: {detail}")
        except discord.Forbidden:
            await reply_error(
                interaction,
                "Bot にBAN権限がないため、BANを解除できませんでした。",
            )
            return
        except discord.HTTPException as e:
            await reply_error(interaction, f"BAN解除に失敗しました（{e}）。")
            return
        await self._send_unban_log(guild, user, executor, detail)
        await interaction.response.send_message(
            f"✅ {user}（ID: {target_id}）のBANを解除しました。",
            ephemeral=True,
        )

    @mod_group.command(
        name="pardon", description="直近の処罰1件を取り消します"
    )
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.describe(
        member="対象メンバー",
        reason=f"取り消しの理由（任意、{MOD_REASON_MAX_LENGTH}文字まで）",
    )
    async def mod_pardon(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: str = None,
    ):
        """直近の処罰1件を「なかったこと」にする。

        違反履歴の最新1件を削除し、取り消した記録がタイムアウトで
        対象が現在もタイムアウト中なら解除も行う。キック・BAN の
        記録は削除のみ (BAN 解除は /mod unban の領分)。お知らせと
        DM は送らず、処罰ログにだけ残す。
        """
        guild = interaction.guild
        executor = interaction.user
        if guild is None or not isinstance(executor, discord.Member):
            await reply_error(
                interaction, "このコマンドはサーバー内でのみ使えます。"
            )
            return
        detail, error = parse_mod_reason(reason)
        if error is not None:
            await reply_error(interaction, error)
            return
        error = manual_target_error(
            executor.id,
            member.id,
            self.bot.user.id if self.bot.user is not None else 0,
            guild.owner_id,
            executor.top_role.position,
            member.top_role.position,
        )
        if error is not None:
            await reply_error(interaction, error)
            return
        removed = db.delete_latest_infraction(guild.id, member.id)
        if removed is None:
            await interaction.response.send_message(
                f"{member.mention} には取り消せる処罰がありません。",
                ephemeral=True,
            )
            return

        note = None
        if should_lift_timeout(
            removed["punishment"],
            member.timed_out_until,
            discord.utils.utcnow(),
        ):
            try:
                await member.timeout(
                    None, reason=f"処罰取り消し: {detail}"
                )
                note = "タイムアウトも解除しました。"
            except (discord.Forbidden, discord.HTTPException):
                note = (
                    "⚠️ タイムアウトの解除に失敗しました"
                    "（Bot の権限・ロール階層を確認してください）。"
                    "記録の削除は完了しています。"
                )

        remaining = db.count_infractions(
            guild.id, member.id, time.time() - INFRACTION_WINDOW_SECONDS
        )
        date = datetime.datetime.fromtimestamp(
            removed["created_at"]
        ).strftime("%Y-%m-%d %H:%M")
        reason_label = REASON_LABELS.get(
            removed["reason"], removed["reason"]
        )
        punishment_label = PUNISHMENT_LABELS.get(
            removed["punishment"], removed["punishment"]
        )
        detail_part = (
            f"（{removed['detail']}）" if removed["detail"] else ""
        )
        summary = f"{date} {reason_label}{detail_part} → {punishment_label}"
        await self._send_pardon_log(
            guild, member, executor, summary, detail, remaining, note
        )
        message = (
            f"✅ {member.mention} の直近の処罰を取り消しました"
            f"（{summary}）。"
        )
        if note:
            message += note
        message += f"直近30日の違反: {remaining} 件。"
        await interaction.response.send_message(message, ephemeral=True)

    async def _send_unban_log(self, guild, user, executor, detail):
        """BAN解除を処罰ログチャンネルへ記録する (違反履歴には残さない)。"""
        channel_id = settings.get_automod_log_channel_id(guild.id)
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(title="🛡️ BAN解除", color=COLOR_SUCCESS)
        embed.add_field(
            name="対象",
            value=f"{user.mention} ({user})\nID: {user.id}",
            inline=False,
        )
        embed.add_field(
            name="実行者",
            value=f"{executor.mention} ({executor})",
            inline=False,
        )
        embed.add_field(name="理由", value=detail, inline=False)
        embed.timestamp = discord.utils.utcnow()
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    async def _send_pardon_log(
        self, guild, member, executor, summary, detail, remaining, note
    ):
        """処罰取り消しを処罰ログチャンネルへ記録する。

        summary は取り消した記録の要約 (日時・理由・処罰)、detail は
        取り消し理由、remaining は削除後の直近30日の違反回数、note は
        タイムアウト解除の結果 (無ければ None)。
        """
        channel_id = settings.get_automod_log_channel_id(guild.id)
        if not channel_id:
            return
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(title="🕊️ 処罰取り消し", color=COLOR_SUCCESS)
        embed.add_field(
            name="対象",
            value=f"{member.mention} ({member})\nID: {member.id}",
            inline=False,
        )
        embed.add_field(
            name="実行者",
            value=f"{executor.mention} ({executor})",
            inline=False,
        )
        embed.add_field(
            name="取り消した処罰", value=summary, inline=False
        )
        embed.add_field(name="取り消し理由", value=detail, inline=False)
        embed.add_field(
            name="違反回数（直近30日）", value=f"{remaining} 回", inline=True
        )
        if note:
            embed.add_field(name="備考", value=note, inline=False)
        embed.timestamp = discord.utils.utcnow()
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(AutoModCog(bot))
