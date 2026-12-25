from collections.abc import Mapping
from typing import override

from app import settings
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.adapters.http import ImplementsFormPost
from app.adapters.http import ImplementsHttp
from app.result import OnSuccess


def response(
    url: str,
    body: str | bytes = "",
    *,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(
        status=status,
        url=url,
        headers=dict(headers or {}),
        body=body.encode() if isinstance(body, str) else body,
    )


class TableHttp(ImplementsHttp, ImplementsFormPost):
    """Answers from a table of URLs; a URL not in the table is a network error. Every
    request is recorded."""

    __slots__ = ("_pages", "gets", "posts")

    def __init__(self) -> None:
        self._pages: dict[str, HttpResponse | HttpError] = {}
        self.gets: list[str] = []
        self.posts: list[tuple[str, object, dict[str, str]]] = []

    def serve(self, url: str, reply: HttpResponse | HttpError | str) -> None:
        # NOTE: `HttpError` is a string enum, so it is tested for before `str`.
        if isinstance(reply, HttpError | HttpResponse):
            self._pages[url] = reply
        else:
            self._pages[url] = response(url, reply)

    @override
    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        self.gets.append(url)

        return self._pages.get(url, HttpError.NETWORK)

    @override
    async def post_json(
        self,
        url: str,
        payload: object,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        self.posts.append((url, payload, dict(headers or {})))

        return self._pages.get(url, HttpError.NETWORK)

    @override
    async def post_form(
        self,
        url: str,
        fields: Mapping[str, str],
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = settings.SOURCE_FETCH_TIMEOUT_SECONDS,
    ) -> OnSuccess[HttpResponse]:
        self.posts.append((url, dict(fields), dict(headers or {})))

        return self._pages.get(url, HttpError.NETWORK)

    @override
    async def close(self) -> None:
        return None
