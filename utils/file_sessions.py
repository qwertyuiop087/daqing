"""Release inactive file-processing sessions held by the in-memory FSM."""
import asyncio
import logging
import time

from aiogram import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from states import (
    AddAreaCodeStates,
    AdminStates,
    ClassifyStates,
    CutByPhoneStates,
    DedupStates,
    DoubleRowStates,
    ExtractStates,
    ImageZipSplitStates,
    ImageZipMergeStates,
    LetterStates,
    MergeStates,
    PhoneCheckStates,
    PhoneSubtractStates,
    PlateStates,
    RenameStates,
    SortStates,
    SplitStates,
    VcfStates,
    XlsxStates,
    ZipStates,
)
from utils.helpers import remove_workdir

FILE_STATES = frozenset(
    state
    for group in (
        AddAreaCodeStates, ClassifyStates, CutByPhoneStates, DedupStates,
        DoubleRowStates, ExtractStates, ImageZipSplitStates, ImageZipMergeStates, LetterStates, MergeStates, PhoneCheckStates, PhoneSubtractStates, PlateStates,
        RenameStates, SortStates, SplitStates, VcfStates, XlsxStates, ZipStates,
    )
    for state in group.__all_states_names__
) | frozenset((
    AdminStates.imdb_apple_delete_upload.state,
    AdminStates.imdb_apple_delete_download.state,
    AdminStates.imdb_apple_delete_confirm.state,
    AdminStates.imdb_apple_delete_running.state,
))
IMAGE_STATES = frozenset((*ImageZipSplitStates.__all_states_names__, *LetterStates.__all_states_names__,
                         *ImageZipMergeStates.__all_states_names__))
IMAGE_IDLE_SECONDS = 8 * 60


class FileSessionCleanup(BaseMiddleware):
    def __init__(self, storage: MemoryStorage, idle_seconds: float, bot=None) -> None:
        self.storage = storage
        self.idle_seconds = idle_seconds
        self._active: dict[StorageKey, int] = {}
        self._expires: dict[StorageKey, float] = {}
        self.bot = bot

    async def __call__(self, handler, event, data):
        state: FSMContext | None = data.get("state")
        if state is None:
            return await handler(event, data)

        key = state.key
        self._active[key] = self._active.get(key, 0) + 1
        try:
            return await handler(event, data)
        finally:
            self._active[key] -= 1
            if self._active[key] == 0:
                del self._active[key]
                record = self.storage.storage.get(key)
                if record and record.state in FILE_STATES:
                    idle = IMAGE_IDLE_SECONDS if record.state in IMAGE_STATES else self.idle_seconds
                    self._expires[key] = time.monotonic() + idle
                else:
                    self._expires.pop(key, None)
                    if record and record.state is None and not record.data:
                        self.storage.storage.pop(key, None)

    def managed_workdirs(self) -> set[str]:
        """Keep the disk sweeper away from working or resumable sessions."""
        workdirs = set()
        for key in self._active.keys() | self._expires.keys():
            record = self.storage.storage.get(key)
            if record and (workdir := record.data.get("workdir")):
                workdirs.add(workdir)
        return workdirs

    async def expire_idle(self) -> int:
        cutoff = time.monotonic()
        expired = 0
        workdirs = []
        notices = []
        for key, deadline in list(self._expires.items()):
            if deadline > cutoff or key in self._active:
                continue
            del self._expires[key]
            record = self.storage.storage.get(key)
            if record is None or record.state not in FILE_STATES:
                continue
            if workdir := record.data.get("workdir"):
                workdirs.append(workdir)
            if self.bot and record.state in IMAGE_STATES and (
                record.data.get("source") or record.data.get("paired_txt") or record.data.get("rows_path")
                or record.data.get("zip_sources")
            ):
                notices.append((key, record.state in LetterStates.__all_states_names__))
            # Remove the FSM data before yielding. New uploads get their own workdir.
            del self.storage.storage[key]
            expired += 1
        if workdirs:
            await asyncio.to_thread(_remove_workdirs, workdirs)
        for key, letter in notices:
            try:
                await asyncio.wait_for(self.bot.send_message(
                    key.chat_id, "已闲置 8 分钟，文件已清理，本次未扣次数。"
                    + ("请重新打开「定制图」并上传名单。" if letter else "请重新打开「图片工具」并上传 ZIP。"),
                    message_thread_id=key.thread_id,
                ), timeout=5)
            except Exception:
                logging.warning("无法发送图片拆包超时提醒")
        return expired

    async def run(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                expired = await self.expire_idle()
                if expired:
                    logging.info("已清理 %d 个闲置文件会话", expired)
            except Exception:
                logging.exception("闲置文件会话清理失败")


def _remove_workdirs(workdirs: list[str]) -> None:
    for workdir in workdirs:
        remove_workdir(workdir)
