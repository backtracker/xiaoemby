#!/usr/bin/env python3
import asyncio
import logging
import os
import random
import re
from dataclasses import asdict
from logging.handlers import RotatingFileHandler
from xiaomusic.version import __version__
from xiaomusic.auth import AuthManager
from xiaomusic.command_handler import CommandHandler
from xiaomusic.config import Config
from xiaomusic.config_manager import ConfigManager

from xiaomusic.conversation import ConversationPoller
from xiaomusic.crontab import Crontab
from xiaomusic.device_manager import DeviceManager
from xiaomusic.events import CONFIG_CHANGED, DEVICE_CONFIG_CHANGED, EventBus
from xiaomusic.music_library import MusicLibrary
from xiaomusic.utils.system_utils import deepcopy_data_no_sensitive_info
from xiaomusic.utils.text_utils import chinese_to_number
from xiaomusic.utils.emby_utils import EmbyUtil
from xiaomusic.utils import daily_recommend as daily_recommend_module


class XiaoMusic:
    def __init__(self, config: Config):
        self.config = config

        # 初始化事件总线
        self.event_bus = EventBus()

        # 初始化认证管理器（延迟初始化部分属性）
        self.auth_manager = None

        # 初始化设备管理器（延迟初始化）
        self.device_manager = None

        self.running_task = []

        # 正在生成今日推荐的设备 did 集合：防止重复口令并发生成与重复 TTS 播报
        self._daily_recommend_generating: set[str] = set()

        # 音乐库管理器（延迟初始化，在配置准备好之后）
        self.music_library = None

        # 命令处理器（延迟初始化，在配置准备好之后）
        self.command_handler = None

        # 配置管理器（延迟初始化）
        self.config_manager = None

        # 初始化配置
        self.init_config()

        self.online_music_service = None

        # 初始化对话轮询器（延迟初始化，在配置和服务准备好之后）
        self.conversation_poller = None

        # 初始化日志
        self.setup_logger()

        # 初始化配置管理器（在日志准备好之后）
        self.config_manager = ConfigManager(
            config=self.config,
            log=self.log,
        )

        # 尝试从设置里加载配置
        config_data = self.config_manager.try_init_setting()
        if config_data:
            self.update_config_from_setting(config_data)

        # 计划任务 - 在加载配置后初始化，确保时区配置被正确应用
        self.log.info(f"准备初始化Crontab，当前配置的时区为: {self.config.timezone}")
        self.crontab = Crontab(self.log, self.config.timezone)
        self.log.info("Crontab初始化完成")
        # 初始化后重新加载配置，确保定时任务使用正确的时区
        self.crontab.reload_config(self)
        self.log.info("定时任务配置重新加载完成")

        # 初始化 EmbyUtil
        self._init_emby_util()

        # 初始化音乐库管理器（在配置准备好之后）
        self.music_library = MusicLibrary(
            config=self.config,
            log=self.log,
            event_bus=self.event_bus,
            emby_util=self.emby_util,
        )

        # 启动时重新生成一次播放列表
        self.music_library.gen_all_music_list()

        # 初始化设备管理器（在配置准备好之后）
        self.device_manager = DeviceManager(
            config=self.config,
            log=self.log,
            xiaomusic=self,
        )

        # 初始化认证管理器（在配置和设备管理器准备好之后）
        self.auth_manager = AuthManager(
            config=self.config,
            log=self.log,
            device_manager=self.device_manager,
        )



        # 初始化对话轮询器（在 device_id_did 准备好之后）
        self.conversation_poller = ConversationPoller(
            config=self.config,
            log=self.log,
            auth_manager=self.auth_manager,
            device_manager=self.device_manager,
        )

        # 初始化命令处理器（在所有依赖准备好之后）
        self.command_handler = CommandHandler(
            config=self.config,
            log=self.log,
            xiaomusic_instance=self,
        )

        # 启动统计


        # 订阅配置变更事件
        self.event_bus.subscribe(CONFIG_CHANGED, self.save_cur_config)
        self.event_bus.subscribe(DEVICE_CONFIG_CHANGED, self.save_cur_config)

        debug_config = deepcopy_data_no_sensitive_info(self.config)
        self.log.info(f"Startup OK. {debug_config}")



    def init_config(self):
        # 确保必要的目录存在
        if not os.path.exists(self.config.temp_path):
            os.makedirs(self.config.temp_path)

        if not os.path.exists(self.config.conf_path):
            os.makedirs(self.config.conf_path)

        if not os.path.exists(self.config.cache_dir):
            os.makedirs(self.config.cache_dir)

        self.continue_play = self.config.continue_play

    def setup_logger(self):
        log_format = f"%(asctime)s [{__version__}] [%(levelname)s] %(filename)s:%(lineno)d: %(message)s"
        date_format = "[%Y-%m-%d %H:%M:%S]"
        formatter = logging.Formatter(fmt=log_format, datefmt=date_format)

        self.log = logging.getLogger("xiaomusic")
        self.log.handlers.clear()  # 清除已有的 handlers
        self.log.setLevel(logging.DEBUG if self.config.verbose else logging.INFO)

        # 文件日志处理器
        log_file = self.config.log_file
        log_path = os.path.dirname(log_file)
        if log_path and not os.path.exists(log_path):
            os.makedirs(log_path)
        if os.path.exists(log_file):
            try:
                os.remove(log_file)
            except Exception as e:
                print(f"无法删除旧日志文件: {log_file} {e}")

        file_handler = RotatingFileHandler(
            self.config.log_file,
            maxBytes=10 * 1024 * 1024,
            backupCount=1,
            encoding="utf-8",
        )
        file_handler.stream.flush()
        file_handler.setFormatter(formatter)
        self.log.addHandler(file_handler)

        # 控制台日志处理器
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        self.log.addHandler(console_handler)





    async def run_forever(self):
        self.log.info("run_forever start")
        self.crontab.start()
        await self.auth_manager.init_all_data()
        # 启动对话循环，传递回调函数
        await self.conversation_poller.run_conversation_loop(
            self.do_check_cmd, self.reset_timer_when_answer
        )

    # 匹配命令
    async def do_check_cmd(self, did="", query="", ctrl_panel=True, **kwargs):
        """检查并执行命令（委托给 command_handler）"""
        return await self.command_handler.do_check_cmd(did, query, ctrl_panel, **kwargs)

    # 重置计时器
    async def reset_timer_when_answer(self, answer_length, did):
        await self.device_manager.devices[did].reset_timer_when_answer(answer_length)

    def append_running_task(self, task):
        self.running_task.append(task)

    async def cancel_all_tasks(self):
        if len(self.running_task) == 0:
            self.log.info("cancel_all_tasks no task")
            return
        for task in self.running_task:
            self.log.info(f"cancel_all_tasks {task}")
            task.cancel()
        await asyncio.gather(*self.running_task, return_exceptions=True)
        self.running_task = []

    async def is_task_finish(self):
        if len(self.running_task) == 0:
            return True
        task = self.running_task[0]
        if task and task.done():
            return True
        return False

    async def check_replay(self, did):
        return await self.device_manager.devices[did].check_replay()

    def did_exist(self, did):
        return did in self.device_manager.devices

    # 播放一个 url
    async def play_url(self, did="", arg1="", **kwargs):
        self.log.info(f"手动推送链接：{arg1}")
        url = arg1
        return await self.device_manager.devices[did].group_player_play(url)



    # 口令:刷新列表
    async def gen_music_list(self, **kwargs):
        self.music_library.gen_all_music_list()
        self.update_all_playlist()
        self.log.info("gen_music_list ok")
    
    # 口令:关闭语音口令
    async def set_pull_ask_off(self, did="", **kwargs):
        """关闭语音口令开关

        Args:
            did: 设备ID
        """
        try:
            # 更新配置
            data = asdict(self.getconfig())
            data["enable_pull_ask"] = False
            await self.saveconfig(data)
            
            # 同时执行停止播放操作
            if did in self.device_manager.devices:
                await self.stop(did=did, arg1="notts")
            
            # 发送反馈消息
            self.log.info("语音口令已关闭")
            if did in self.device_manager.devices:
                await self.device_manager.devices[did].do_tts("语音口令已关闭")
        except Exception as e:
            self.log.exception(f"关闭语音口令失败: {e}")
            if did in self.device_manager.devices:
                await self.device_manager.devices[did].do_tts("关闭语音口令失败")


    # ===========================================================

    def _find_real_music_list_name(self, list_name):
        """模糊搜索播放列表名称（委托给 music_library）"""
        return self.music_library.find_real_music_list_name(list_name)

    # 口令:播放歌单
    async def play_music_list(self, did="", arg1="", **kwargs):
        parts = arg1.split("|")
        list_name = parts[0]

        music_name = ""
        if len(parts) > 1:
            music_name = parts[1]
        return await self.do_play_music_list(did, list_name, music_name)

    async def do_play_music_list(self, did, list_name, music_name=""):
        # 查找并获取真实的音乐列表名称
        list_name = self._find_real_music_list_name(list_name)
        # 检查音乐列表是否存在，如果不存在则进行语音提示并返回
        if list_name not in self.music_library.music_list:
            await self.do_tts(did, f"播放列表{list_name}不存在")
            return

        # 调用设备播放音乐列表的方法
        await self.device_manager.devices[did].play_music_list(list_name, music_name)

    # 口令:播放列表第
    async def play_music_list_index(self, did="", arg1="", index=None, **kwargs):
        if index is not None:
            # 使用正则匹配到的数字索引
            try:
                index = int(index)
            except ValueError:
                # 如果转换失败，尝试中文数字转换
                index = chinese_to_number(str(index))
            
            # 提取列表名（支持阿拉伯数字和中文数字）
            patternarg = r"^播(?:放)?列表第(?:\d+|[零一二三四五六七八九十百千万亿]+)首(.*)"
            matcharg = re.match(patternarg, arg1)
            list_name = matcharg.groups()[0] if matcharg else ""
            list_name = self._find_real_music_list_name(list_name)
        else:
            # 传统匹配方式
            patternarg = r"^([零一二三四五六七八九十百千万亿]+)个(.*)"
            # 匹配参数
            matcharg = re.match(patternarg, arg1)
            if not matcharg:
                return await self.play_music_list(did, arg1)

            chinese_index = matcharg.groups()[0]
            list_name = matcharg.groups()[1]
            list_name = self._find_real_music_list_name(list_name)
            index = chinese_to_number(chinese_index)
        
        if list_name not in self.music_library.music_list:
            await self.do_tts(did, f"播放列表{list_name}不存在")
            return
        play_list = self.music_library.music_list[list_name]
        if 0 <= index - 1 < len(play_list):
            music_name = play_list[index - 1]
            self.log.info(f"即将播放 ${arg1} 里的第 ${index} 个: ${music_name}")
            await self.device_manager.devices[did].play_music_list(
                list_name, music_name
            )
            return
        await self.do_tts(did, f"播放列表{list_name}中找不到第${index}个")

    # 口令:播放歌曲
    async def play(self, did="", arg1="", **kwargs):
        # 从 kwargs 中获取匹配到的参数
        name = kwargs.get("name", "")
        artist = kwargs.get("artist", "")
        album = kwargs.get("album", "")
        genre = kwargs.get("genre", "")
        is_favorite = kwargs.get("is_favorite", None)
        year = kwargs.get("year", None)
        emby_user_id = kwargs.get("emby_user_id", None)  # 获取指定的用户ID
        
        # 转换中文数字的年份为阿拉伯数字
        if year:
            # 检查是否是中文数字（包含中文数字字符）
            if any(char in "零一二三四五六七八九十百千万亿" for char in year):
                try:
                    from xiaomusic.utils.text_utils import chinese_to_year
                    year = str(chinese_to_year(year))
                except Exception as e:
                    self.log.error(f"转换中文年份失败: {e}")
                    year = None
        # 初始化年份相关参数
        years = None
        min_premiere_date = None
        max_premiere_date = None
        # 判断是否是年份之前或之后的命令
        if year and "之前" in arg1:
            # 年份之前的命令，设置 max_premiere_date 为年份的1月1日
            max_premiere_date = f"{year}-01-01"
        elif year and "之后" in arg1:
            # 年份之后的命令，设置 min_premiere_date 为年份的1月1日
            min_premiere_date = f"{year}-01-01"
        elif year:
            # 确切年份的命令
            years = year
        
        # 如果没有匹配到参数，使用传统方式解析
        if not any([name, artist, album, genre, is_favorite, year]):
            parts = arg1.split("|")
            search_key = parts[0]
            name = parts[1] if len(parts) > 1 else search_key
            if not name:
                name = search_key
            
            # 如果是简单的"播放音乐"或"来点音乐"，不设置name参数
            if name in ["播放音乐", "来点音乐", "播放歌曲", "来点歌曲"]:
                name = ""

        # 简单「播放音乐」无需任何检索条件：直接用本地已加载的曲库随机组歌单。
        if (
            not name and not artist and not album and not genre
            and not is_favorite and not years and not search_key
        ):
            local_names = list(self.music_library.all_music.keys())
            if local_names:
                random.shuffle(local_names)
                playlist = local_names[: min(50, len(local_names))]
                self.music_library.update_music_list_json("本地随机", playlist)
                self.log.info(f"从本地曲库随机选取 {len(playlist)} 首，未调用 Emby 搜索接口")
                await self.do_play_music_list(did, "本地随机", playlist[0])
                return

        # 使用 EmbyUtil 获取音乐
        if self.emby_util:
            try:
                # 当name为空时，传递None给search_music方法
                emby_name = name if name else None
                self.log.info(f"使用 Emby 搜索音乐: name={emby_name}, artist={artist}, album={album}, genre={genre}, is_favorite={is_favorite}, years={years}, min_premiere_date={min_premiere_date}, max_premiere_date={max_premiere_date}, emby_user_id={emby_user_id}")
                # 使用 asyncio.to_thread 运行同步方法
                audio_list = await asyncio.to_thread(
                    self.emby_util.search_music,
                    name=emby_name,
                    artist=artist,
                    album=album,
                    genre=genre,
                    is_favorite=is_favorite,
                    years=years,
                    min_premiere_date=min_premiere_date,
                    max_premiere_date=max_premiere_date,
                    user_id=emby_user_id  # 传递用户ID
                )
                
                if audio_list:
                    # 构建播放列表
                    playlist_name = f"Emby音乐"
                    music_list = []
                    # 直接将Audio对象存储到all_music字典中，保持顺序
                    for audio in audio_list:
                        music_name = f"{audio.name} - {audio.album} - {audio.album_artist}"
                        self.music_library.all_music[music_name] = audio
                        music_list.append(music_name)
                    
                    # 更新音乐库，直接传递歌曲名称列表
                    self.music_library.update_music_list_json(playlist_name, music_list)
                    
                    # 播放音乐
                    await self.do_play_music_list(did, playlist_name, music_list[0])
                    return
                else:
                    # Emby搜索未找到结果，返回
                    self.log.info(f"Emby 未找到匹配的音乐")
                    return
            except Exception as e:
                import traceback
                self.log.error(f"Emby 搜索音乐失败: {e}")
                self.log.error(f"详细错误信息: {traceback.format_exc()}")
                # Emby搜索失败，返回
                return
        
        # 如果 EmbyUtil 不可用，使用传统方式
        # 根据参数构建搜索关键词
        search_key = arg1
        if artist:
            search_key = f"{artist}的歌"
        elif album:
            search_key = f"{album}专辑"
        elif genre:
            search_key = f"{genre}风格的歌"
        return await self.do_play(did, name, search_key)

    # 网页面板搜索播放
    async def do_play(self, did, name, search_key=""):
        return await self.device_manager.devices[did].play(name, search_key)



    # 口令:下一首
    async def play_next(self, did="", **kwargs):
        return await self.device_manager.devices[did].play_next()

    # 口令:上一首
    async def play_prev(self, did="", **kwargs):
        return await self.device_manager.devices[did].play_prev()

    # 口令:停止
    async def stop(self, did="", arg1="", **kwargs):
        return await self.device_manager.devices[did].stop(arg1=arg1)

    # 口令:分钟后关机
    async def stop_after_minute(self, did="", arg1=0, minute=None, **kwargs):
        try:
            if minute is not None:
                # 使用正则匹配到的分钟数
                minute = int(minute)
            else:
                # 尝试阿拉伯数字转换中文数字
                minute = int(arg1)
        except (KeyError, ValueError):
            # 如果阿拉伯数字转换失败，尝试中文数字
            minute_str = minute if minute is not None else str(arg1)
            minute = chinese_to_number(str(minute_str))
        return await self.device_manager.devices[did].stop_after_minute(minute)

    # 口令:收藏当前歌曲
    async def add_to_favorites(self, did="", **kwargs):
        device = self.device_manager.devices[did]
        cur_music = device.get_cur_music()
        
        # 获取用户别名（如果有）
        user_alias = kwargs.get("user_alias")
        
        self.log.info(f"收藏当前歌曲: {cur_music}, 用户别名: {user_alias}")
        if not cur_music:
            self.log.warning("没有正在播放的歌曲，无法收藏")
            return False
        music = self.music_library.all_music.get(cur_music)
        if not music:
            self.log.warning(f"在音乐库中未找到当前歌曲: {cur_music}")
            return False
        if self.emby_util:
            # 根据用户别名获取user_id
            user_id = None
            if user_alias:
                user = self.config.get_emby_user_by_alias(user_alias)
                if user:
                    user_id = user.user_id
                    self.log.info(f"使用用户别名 '{user_alias}' 对应的 user_id: {user_id}")
                else:
                    self.log.warning(f"未找到用户别名 '{user_alias}'，使用默认用户")
            
            # 如果没有指定user_id，使用默认用户
            if not user_id:
                default_user = self.config.get_default_emby_user()
                if default_user:
                    user_id = default_user.user_id
                    self.log.info(f"使用默认用户: {default_user.alias} -> user_id: {user_id}")
            
            favorited = self.emby_util.favorite_audio(music.id, user_id=user_id)
            if favorited:
                user_name = user_alias if user_alias else "默认用户"
                await self.do_tts(did, f"{user_name}收藏歌曲成功")
                await device.play(cur_music)
            return favorited
        self.log.warning("Emby未配置，无法收藏歌曲")
        return False



    # ==================== 今日推荐 ====================

    def _register_recommend_tracks(self, rec):
        """把推荐曲目注册进 all_music（播放链路按三段式歌名取 Audio）。"""
        if rec is None or self.music_library is None:
            return
        for audio in rec.tracks:
            name = (
                f"{getattr(audio, 'name', '')} - {getattr(audio, 'album', '')} - "
                f"{getattr(audio, 'album_artist', '')}"
            )
            self.music_library.all_music[name] = audio

    async def generate_daily_recommend(self, renew: bool = False):
        """只生成 / 恢复今日推荐歌单，不触发播放（供定时任务与 HTTP 调用）。

        生成结果无论来自新生成还是当天缓存恢复，都要固化成「今日推荐」歌单，
        否则播放器页刷新列表时仍会拿到上一批曲目（换一批看起来没生效）。
        """
        rec = await asyncio.to_thread(
            daily_recommend_module.generate, self.config, self.emby_util, renew
        )
        # 缓存恢复路径也要注册，保证重启后歌单可播
        self._register_recommend_tracks(rec)
        if rec is not None and getattr(rec, "tracks", None) and self.music_library is not None:
            self.music_library.play_list_update_music("今日推荐", rec.track_names)
        return rec

    # 口令:播放今日推荐
    async def daily_recommend(self, did="", renew=False, **kwargs):
        """生成今日推荐歌单并播放，不播报推荐理由。

        生成放到后台 task，与「生成中」提示并行；同一设备正在生成时
        忽略重复口令，避免静默等待导致用户重复发指令后的多轮 TTS。
        """
        if not self.config.enable_daily_recommend:
            await self.do_tts(did, "今日推荐功能未开启")
            return None

        # 同一设备已在生成/播报流程中时，直接忽略重复口令
        if did in self._daily_recommend_generating:
            self.log.info(f"今日推荐正在生成中，忽略重复口令 did:{did}")
            return None
        self._daily_recommend_generating.add(did)

        try:
            # 收到口令第一时间掐掉小爱原生播放：小米云会把「播放今日推荐」
            # 当成自己的技能先响应并开播，等我们几十秒后生成完再停就晚了。
            device = self.device_manager.devices.get(did)
            if device:
                try:
                    await device.group_force_stop_xiaoai()
                except Exception as exc:
                    self.log.warning(f"今日推荐预停止小爱播放失败: {exc}")

            # 后台生成：与 TTS 提示并行，不额外增加总耗时
            gen_task = asyncio.create_task(
                self.generate_daily_recommend(renew=bool(renew))
            )

            # 命中当天缓存时 generate 秒回，不必多一次「生成中」播报
            if not daily_recommend_module.is_fresh(self.config, renew=bool(renew)):
                try:
                    await self.do_tts(did, "今日推荐歌单生成中，请稍候")
                except Exception as exc:
                    self.log.warning(f"播报今日推荐生成中提示失败: {exc}")

            try:
                rec = await gen_task
            except Exception as exc:
                self.log.exception(f"生成今日推荐失败: {exc}")
                await self.do_tts(did, "今日推荐生成失败，请稍后再试")
                return None

            if not rec.tracks:
                await self.do_tts(did, "今日推荐暂时没有可用歌曲")
                return None

            self._register_recommend_tracks(rec)

            # 歌单已在 generate_daily_recommend 内固化（含换一批 / 缓存恢复）
            await self.do_play_music_list(did, "今日推荐", rec.track_names[0])

            # 不播报生成原因 / 节目串联语，生成完成后直接播放歌单
            self.log.info(
                f"今日推荐生成完成: source={rec.source}, tracks={len(rec.tracks)}, "
                f"reason={rec.reason}"
            )
            return rec
        finally:
            self._daily_recommend_generating.discard(did)

    # 口令:换一批今日推荐
    async def daily_recommend_renew(self, did="", **kwargs):
        return await self.daily_recommend(did=did, renew=True)

    # 口令:不喜欢当前歌曲（30 天内不再推荐）
    async def snooze_current(self, did="", **kwargs):
        if not self.config.enable_daily_recommend:
            await self.do_tts(did, "今日推荐功能未开启")
            return False
        device = self.device_manager.devices[did]
        cur_music = device.get_cur_music()
        audio = self.music_library.all_music.get(cur_music) if cur_music else None
        if not audio:
            await self.do_tts(did, "没有正在播放的歌曲")
            return False
        await asyncio.to_thread(
            daily_recommend_module.snooze_track, self.config, str(audio.id)
        )
        await self.do_tts(did, "收到，这首歌 30 天内不再推荐")
        return True

    # 更新每个设备的歌单
    def update_all_playlist(self):
        """更新每个设备的歌单"""
        for device in self.device_manager.devices.values():
            device.update_playlist()

    # 获取音量
    async def get_volume(self, did="", **kwargs):
        return await self.device_manager.devices[did].get_volume()

    # 获取完整播放状态
    async def get_player_status(self, did="", **kwargs):
        return await self.device_manager.devices[did].get_player_status()

    # 设置音量
    async def set_volume(self, did="", arg1=0, **kwargs):
        if did not in self.device_manager.devices:
            self.log.info(f"设备 did:{did} 不存在, 不能设置音量")
            return
        volume = int(arg1)
        return await self.device_manager.devices[did].set_volume(volume)

    # 获取当前的播放列表
    def get_cur_play_list(self, did):
        return self.device_manager.devices[did].get_cur_play_list()

    # 正在播放中的音乐
    def playingmusic(self, did):
        cur_music = self.device_manager.devices[did].get_cur_music()
        self.log.debug(f"playingmusic. cur_music:{cur_music}")
        return cur_music

    def get_offset_duration(self, did):
        return self.device_manager.devices[did].get_offset_duration()

    # 当前是否正在播放歌曲
    def isplaying(self, did):
        return self.device_manager.devices[did].is_playing

    # 获取当前配置
    def getconfig(self):
        """获取当前配置（委托给 config_manager）"""
        return self.config_manager.get_config()

    # 保存配置并重新启动
    async def saveconfig(self, data):
        """保存配置并重新启动"""
        # 更新配置
        self.update_config_from_setting(data)
        # 配置文件落地
        self.save_cur_config()
        # 重新初始化
        await self.reinit()

    # 把当前配置落地
    def save_cur_config(self):
        """把当前配置落地（委托给 config_manager）"""
        self.config_manager.save_cur_config(self.device_manager.devices)

    def update_config_from_setting(self, data):
        """从设置更新配置"""
        # 委托给 config_manager 更新配置
        self.config_manager.update_config(data)

        # 重新初始化配置相关的属性
        self.init_config()

        debug_config = deepcopy_data_no_sensitive_info(self.config)
        self.log.info(f"update_config_from_setting ok. data:{debug_config}")

        self.log.info("语音控制已启动, 支持播放、暂停、停止、下一首、上一首等命令")



        # 重新加载计划任务（仅在crontab已初始化时执行）
        if hasattr(self, 'crontab') and self.crontab:
            self.crontab.reload_config(self)

    # 重新初始化
    def _init_emby_util(self):
        """初始化/重建 EmbyUtil（配置变更后重新登录）"""
        try:
            self.emby_util = EmbyUtil(
                host=self.config.emby_host,
                user_id=self.config.emby_user_id,
                log=self.log,
                version=__version__,
                username=self.config.emby_username,
                password=self.config.emby_password,
                api_key=self.config.emby_api_key,
            )
            self.log.info("EmbyUtil initialized successfully")
        except Exception as e:
            self.log.error(f"Failed to initialize EmbyUtil: {e}")
            self.emby_util = None
        if hasattr(self, "music_library") and self.music_library:
            self.music_library.emby_util = self.emby_util

    async def reinit(self):
        for handler in self.log.handlers:
            handler.close()
        self.setup_logger()
        self._init_emby_util()
        await self.auth_manager.init_all_data()
        self.music_library.gen_all_music_list()
        self.update_all_playlist()

        debug_config = deepcopy_data_no_sensitive_info(self.config)
        self.log.info(f"reinit success. data:{debug_config}")

    # 获取所有设备
    async def getalldevices(self, **kwargs):
        device_list = []
        try:
            device_list = await self.auth_manager.mina_service.device_list()
        except Exception as e:
            self.log.warning(f"Execption {e}")
            # 重新初始化
            await self.reinit()
        return device_list

    async def debug_play_by_music_url(self, arg1=None):
        if arg1 is None:
            arg1 = {}
        data = arg1
        device_id = self.config.get_one_device_id()
        self.log.info(f"debug_play_by_music_url: {data} {device_id}")
        return await self.auth_manager.mina_service.ubus_request(
            device_id,
            "player_play_music",
            "mediaplayer",
            data,
        )



    async def do_tts(self, did, value):
        return await self.device_manager.devices[did].do_tts(value)
