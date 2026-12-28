from datetime import date as date_type

from app.models import ReaderLanguage
from app.texts._common import Texts
from app.texts.en import EN
from app.texts.zh import ZH

_CATALOGUE = {ReaderLanguage.EN: EN, ReaderLanguage.ZH: ZH}
_ZH_WEEKDAYS = "一二三四五六日"


def texts_in(language: ReaderLanguage) -> Texts:
    return _CATALOGUE[language]


def long_date(date: str, language: ReaderLanguage) -> str:
    day = date_type.fromisoformat(date)

    match language:
        case ReaderLanguage.ZH:
            weekday = _ZH_WEEKDAYS[day.weekday()]

            return f"{day.month}月{day.day}日 星期{weekday}"
        case _:
            return f"{day:%A}, {day.day} {day:%B}"
