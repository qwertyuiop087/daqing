"""注册所有路由。"""
from aiogram import Dispatcher

from handlers import (
    add_area_code,
    backup,
    classify,
    cut_by_phone,
    dedup,
    double_row,
    extract,
    image_credit_admin,
    image_zip_split,
    membership,
    merge,
    phone_check,
    plate,
    rename,
    sort,
    split,
    start,
    vcf,
    xlsx_convert,
    zip_extract,
)


def register_all_routers(dp: Dispatcher) -> None:
    dp.include_router(phone_check.reply_router)
    dp.include_router(start.router)
    dp.include_router(membership.router)
    dp.include_router(phone_check.router)
    dp.include_router(extract.router)
    dp.include_router(add_area_code.router)
    dp.include_router(cut_by_phone.router)
    dp.include_router(image_credit_admin.router)
    dp.include_router(image_zip_split.router)
    dp.include_router(split.router)
    dp.include_router(zip_extract.router)
    dp.include_router(rename.router)
    dp.include_router(vcf.router)
    dp.include_router(double_row.router)
    dp.include_router(dedup.router)
    dp.include_router(classify.router)
    dp.include_router(merge.router)
    dp.include_router(sort.router)
    dp.include_router(plate.router)
    dp.include_router(xlsx_convert.router)
    dp.include_router(backup.router)
