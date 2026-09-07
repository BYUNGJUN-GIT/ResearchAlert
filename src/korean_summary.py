"""Gemini API로 논문 초록을 읽고 자연스러운 한국어 핵심 문장을 생성한다."""

from __future__ import annotations

from dataclasses import replace
import json
import re
import time
from typing import Any, Iterable

from google import genai


# 일시적 과부하(503)·무료 한도(429)에는 전체 요약 요청에서 최대 30분까지 재시도한다.
MAX_TRANSIENT_RETRY_SECONDS = 30 * 60


def summarize_in_korean(papers: Iterable[Any], api_key: str) -> list[Any]:
    """최대 10편의 제목·초록을 한 요청으로 보내 각각 한 문장 한국어 요약을 생성한다.

    무료 티어의 분당 생성 요청 한도를 피하기 위해 논문별 요청을 만들지 않는다.
    """
    paper_list = list(papers)
    if not paper_list:
        return []
    client = genai.Client(api_key=api_key)
    deadline = time.monotonic() + MAX_TRANSIENT_RETRY_SECONDS
    summaries = _generate_batch_summaries(client, paper_list, deadline)
    return [replace(paper, summary_ko=summary) for paper, summary in zip(paper_list, summaries, strict=True)]


def _generate_batch_summaries(client: Any, papers: list[Any], deadline: float) -> list[str]:
    records = [
        {"index": index, "title": paper.title, "abstract": paper.abstract}
        for index, paper in enumerate(papers, start=1)
    ]
    prompt = (
        "아래 논문들의 제목과 초록 전체를 읽으세요. 각 논문에 대해 연구의 핵심 방법 또는 대상과 "
        "가장 중요한 결과를 정확한 학술 한국어 한 문장으로 새로 요약하세요. 초록 문장을 그대로 번역하거나 "
        "이어 붙이지 말고 내용을 압축해 작성하세요. 원문에 없는 해석, 수치, 인과관계는 추가하지 말고 "
        "전문 용어와 단위는 정확히 보존하세요.\n\n"
        "반드시 다른 설명이나 Markdown 코드 블록 없이 다음 JSON만 출력하세요:\n"
        '{"summaries":[{"index":1,"summary_ko":"..."}]}\n\n'
        f"논문 목록:\n{json.dumps(records, ensure_ascii=False)}"
    )
    attempt = 0
    while True:
        try:
            response = client.models.generate_content(model="gemini-3-flash-preview", contents=prompt)
            return _parse_batch_response(response.text or "", len(papers))
        except Exception as error:
            message = str(error)
            if not any(status in message for status in ("429", "503")):
                raise RuntimeError(f"한국어 요약 생성 실패: {error}") from error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("한국어 요약 생성 실패: Gemini 재시도 30분 제한에 도달했습니다.") from error
            delay = min(_retry_delay_seconds(message, attempt), max(1, int(remaining)))
            reason = "무료 한도" if "429" in message else "일시적 서버 과부하"
            print(f"Gemini {reason}: {delay}초 후 요약 묶음 요청을 재시도합니다. (남은 대기 예산 {int(remaining)}초)")
            time.sleep(delay)
            attempt += 1


def _parse_batch_response(value: str, expected_count: int) -> list[str]:
    """Gemini의 JSON 응답에서 논문 순서에 맞는 한국어 요약을 검증한다."""
    cleaned = value.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as error:
        raise RuntimeError("한국어 요약 생성 실패: Gemini가 JSON 형식으로 응답하지 않았습니다.") from error
    items = payload.get("summaries") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("한국어 요약 생성 실패: Gemini 응답에 summaries 목록이 없습니다.")
    by_index: dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        summary = item.get("summary_ko")
        if isinstance(index, int) and isinstance(summary, str) and summary.strip():
            by_index[index] = summary.strip()
    missing = [str(index) for index in range(1, expected_count + 1) if index not in by_index]
    if missing:
        raise RuntimeError(f"한국어 요약 생성 실패: {', '.join(missing)}번 논문의 요약이 없습니다.")
    return [by_index[index] for index in range(1, expected_count + 1)]


def _retry_delay_seconds(message: str, attempt: int) -> int:
    """Gemini의 retryDelay를 우선하며, 503에는 지수 백오프를 적용한다."""
    match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+)s", message)
    if match:
        return max(15, int(match.group(1)) + 2)
    return 15 * (2**attempt) if "503" in message else 60
