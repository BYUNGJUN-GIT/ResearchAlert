"""Gemini API로 논문 초록을 읽고 자연스러운 한국어 핵심 문장을 생성한다."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
import re
import time
from typing import Any, Iterable

from google import genai


# Gemini 무료 티어의 분당 생성 요청 한도(현재 5회)를 넘지 않도록 여유를 둔다.
REQUEST_INTERVAL_SECONDS = 13
# 일시적 과부하(503)·무료 한도(429)에는 전체 실행에서 최대 30분까지 재시도한다.
MAX_TRANSIENT_RETRY_SECONDS = 30 * 60
# Gemini 무료 티어의 현재 분당 20회보다 낮게 잡아, 503 재시도까지 포함해도 429를 피한다.
MAX_REQUESTS_PER_MINUTE = 15


class _RequestRateLimiter:
    """재시도를 포함한 Gemini 생성 요청을 보수적으로 제한한다."""

    def __init__(self) -> None:
        self._request_times: deque[float] = deque()

    def wait_for_slot(self, deadline: float) -> bool:
        while True:
            now = time.monotonic()
            while self._request_times and now - self._request_times[0] >= 60:
                self._request_times.popleft()
            if len(self._request_times) < MAX_REQUESTS_PER_MINUTE:
                self._request_times.append(now)
                return True
            delay = 60 - (now - self._request_times[0]) + 1
            if now + delay >= deadline:
                return False
            print(f"Gemini 요청 속도 조절: {int(delay)}초 대기합니다.")
            time.sleep(delay)


def summarize_in_korean(papers: Iterable[Any], api_key: str) -> list[Any]:
    """논문별 제목·초록 전체를 읽고 한 문장 한국어 핵심 요약을 생성한다."""
    client = genai.Client(api_key=api_key)
    summarized: list[Any] = []
    retry_deadline = time.monotonic() + MAX_TRANSIENT_RETRY_SECONDS
    rate_limiter = _RequestRateLimiter()
    for index, paper in enumerate(papers):
        if index:
            time.sleep(REQUEST_INTERVAL_SECONDS)
        summary_ko = _generate_summary(client, paper, retry_deadline, rate_limiter)
        if not summary_ko:
            raise RuntimeError(f"한국어 요약 생성 실패 ({paper.title}): 빈 응답")
        summarized.append(replace(paper, summary_ko=summary_ko))
    return summarized


def _generate_summary(client: Any, paper: Any, retry_deadline: float, rate_limiter: _RequestRateLimiter) -> str:
    """무료 티어 제한(429)과 일시적 서버 과부하(503)를 제한 시간까지 재시도한다."""
    prompt = (
        "다음 논문의 제목과 초록 전체를 읽고, 연구의 핵심 방법 또는 대상과 가장 중요한 결과를 "
        "자연스럽고 정확한 학술 한국어 한 문장으로 요약하세요. 초록 문장을 그대로 번역하거나 "
        "이어 붙이지 말고 내용을 압축해 새 문장으로 작성하세요. 원문에 없는 해석, 수치, "
        "인과관계는 추가하지 말고 전문 용어와 단위는 정확히 보존하세요. 요약문만 출력하세요.\n\n"
        f"제목: {paper.title}\n\n초록: {paper.abstract}"
    )
    attempt = 0
    while True:
        if not rate_limiter.wait_for_slot(retry_deadline):
            raise RuntimeError(
                f"한국어 요약 생성 실패 ({paper.title}): Gemini 재시도 30분 제한에 도달했습니다."
            )
        try:
            response = client.models.generate_content(model="gemini-3-flash-preview", contents=prompt)
            return (response.text or "").strip()
        except Exception as error:
            message = str(error)
            if not any(status in message for status in ("429", "503")):
                raise RuntimeError(f"한국어 요약 생성 실패 ({paper.title}): {error}") from error
            remaining = retry_deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"한국어 요약 생성 실패 ({paper.title}): Gemini 재시도 30분 제한에 도달했습니다."
                ) from error
            delay = _retry_delay_seconds(message, attempt)
            delay = min(delay, max(1, int(remaining)))
            reason = "무료 한도" if "429" in message else "일시적 서버 과부하"
            print(f"Gemini {reason}: {delay}초 후 요약 요청을 재시도합니다. (남은 대기 예산 {int(remaining)}초)")
            time.sleep(delay)
            attempt += 1


def _retry_delay_seconds(message: str, attempt: int) -> int:
    """Gemini의 retryDelay를 우선하며, 503에는 짧은 지수 백오프를 적용한다."""
    match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+)s", message)
    if match:
        return max(15, int(match.group(1)) + 2)
    return 15 * (2**attempt) if "503" in message else 60
