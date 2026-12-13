import logging
import datetime
import time
from dataclasses import dataclass

import requests
from googleapiclient.discovery import build
from youtube_transcript_api import (
    AgeRestricted,
    InvalidVideoId,
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeTranscriptApi,
)

from utils import db

SUPADATA_TRANSCRIPT_URL = "https://api.supadata.ai/v1/transcript"
_PREFERRED_LANGS = ("ko", "en")
_PERMANENT_TRANSCRIPT_ERRORS = (
    TranscriptsDisabled,
    AgeRestricted,
    VideoUnavailable,
    VideoUnplayable,
    InvalidVideoId,
    NoTranscriptFound,
)


@dataclass
class TranscriptFetch:
    text: str | None = None
    should_retry: bool = False
    error_message: str | None = None

def get_youtube_service():
    """YouTube API 클라이언트를 생성하여 반환합니다."""
    api_key = db.get_code("YOUTUBE_API_KEY")
    if not api_key:
        raise ValueError("YOUTUBE_API_KEY가 설정되지 않았습니다!")
    return build("youtube", "v3", developerKey=api_key)
    
def get_videos_from_list():
    yesterday = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    video_urls = []
    youtube = get_youtube_service()
    channels = db.get_channels()

    for channel in channels:
        try:
            uploads_id = channel["uploads_playlist_id"]
            channel_id = channel["channel_id"]
            
            # 1. uploads_id가 없다면 API로 구하고 DB 업데이트
            if not uploads_id:
                res = youtube.channels().list(id=channel_id, part="contentDetails,snippet").execute()
                if not res.get("items"): continue
                uploads_id = res["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
                channel_title = res["items"][0]["snippet"]["title"]
                db.update_channel_uploads_id(channel_id, uploads_id, channel_title)
            
            # 2. 영상 정보 가져오기
            playlist_res = youtube.playlistItems().list(
                playlistId=uploads_id, part="snippet", maxResults=10
            ).execute()
            
            for item in playlist_res.get("items", []):
                if item["snippet"]["publishedAt"][:10] >= yesterday:
                    v_id = item["snippet"]["resourceId"]["videoId"]
                    video_urls.append(f"https://www.youtube.com/watch?v={v_id}")
                    print ( "item" + channel_id )
                    if not db.is_video_exists(v_id):
                        print ( "is_video_exists" + v_id )
                        db.upsert_videos(video_id=v_id, channel_id=channel_id, is_posted=False, should_retry=True)
                    
        except Exception as e:
            # 특정 채널에서 에러가 나도 다음 채널은 계속 처리하도록 로깅만 수행
            logging.error(f"Error processing channel {channel.get('name')}: {e}")
            continue
    return video_urls

def _short_error(exc: Exception) -> str:
    return str(exc).split("\n", 1)[0].strip()[:500]


def _content_to_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(item.get("text") or "")
        return " ".join(part for part in parts if part).strip()
    return ""


def _pick_caption_language(items) -> str | None:
    ranked = []
    for item in items:
        snippet = item.get("snippet") or {}
        code = (snippet.get("language") or "").lower().split("-")[0]
        if code not in _PREFERRED_LANGS:
            continue
        kind_rank = 0 if snippet.get("trackKind") == "standard" else 1
        ranked.append((_PREFERRED_LANGS.index(code), kind_rank, code))
    if not ranked:
        return None
    ranked.sort()
    return ranked[0][2]


def _parse_supadata_response(video_id: str, response: requests.Response) -> TranscriptFetch:
    status = response.status_code
    if status == 200:
        payload = response.json()
        text = _content_to_text(payload.get("content"))
        if not text and isinstance(payload.get("result"), dict):
            text = _content_to_text(payload["result"].get("content"))
        if not text:
            return TranscriptFetch(
                should_retry=False,
                error_message=f"Supadata 자막이 비어 있습니다 ({video_id})",
            )
        return TranscriptFetch(text=text)
    if status == 206:
        return TranscriptFetch(
            should_retry=False,
            error_message=f"Supadata 자막 없음 ({video_id})",
        )
    if status in (401, 429) or status >= 500:
        return TranscriptFetch(
            should_retry=True,
            error_message=f"Supadata 일시 오류 ({video_id}): HTTP {status}",
        )
    return TranscriptFetch(
        should_retry=False,
        error_message=f"Supadata 자막 조회 실패 ({video_id}): HTTP {status}",
    )


def _poll_supadata_job(api_key: str, video_id: str, job_id: str | None) -> TranscriptFetch:
    if not job_id:
        return TranscriptFetch(
            should_retry=True,
            error_message=f"Supadata 작업 ID 없음 ({video_id})",
        )

    url = f"{SUPADATA_TRANSCRIPT_URL}/{job_id}"
    for _ in range(10):
        time.sleep(2)
        try:
            response = requests.get(url, headers={"x-api-key": api_key}, timeout=30)
        except requests.RequestException as exc:
            return TranscriptFetch(
                should_retry=True,
                error_message=f"Supadata 작업 조회 실패 ({video_id}): {_short_error(exc)}",
            )
        if response.status_code != 200:
            return _parse_supadata_response(video_id, response)

        body = response.json()
        status = body.get("status")
        if status in (None, "completed"):
            return _parse_supadata_response(video_id, response)
        if status == "failed":
            error = str(body.get("error") or "")
            permanent = "transcript-unavailable" in error.lower() or "no captions" in error.lower()
            return TranscriptFetch(
                should_retry=not permanent,
                error_message=f"Supadata 작업 실패 ({video_id}): {error[:500]}",
            )
    return TranscriptFetch(
        should_retry=True,
        error_message=f"Supadata 작업 대기 시간 초과 ({video_id})",
    )


def _fetch_with_supadata(video_id: str, language: str) -> TranscriptFetch:
    api_key = db.get_code("SUPADATA_API_KEY")
    if not api_key:
        return TranscriptFetch(
            should_retry=True,
            error_message="SUPADATA_API_KEY가 설정되지 않았습니다",
        )

    logging.info(f"Supadata native 자막 조회: {video_id} lang={language}")
    try:
        response = requests.get(
            SUPADATA_TRANSCRIPT_URL,
            params={
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "lang": language,
                "text": "true",
                "mode": "native",
            },
            headers={"x-api-key": api_key},
            timeout=30,
        )
    except requests.RequestException as exc:
        return TranscriptFetch(
            should_retry=True,
            error_message=f"Supadata 요청 실패 ({video_id}): {_short_error(exc)}",
        )

    if response.status_code == 202:
        job_id = None
        try:
            job_id = response.json().get("jobId")
        except ValueError:
            job_id = None
        return _poll_supadata_job(api_key, video_id, job_id)
    return _parse_supadata_response(video_id, response)


def _fallback_transcript(video_id: str, cause: Exception) -> TranscriptFetch:
    logging.error(f"자막 직접 조회 실패 ({video_id}): {type(cause).__name__}: {_short_error(cause)}")
    try:
        youtube = get_youtube_service()
        response = youtube.captions().list(part="snippet", videoId=video_id).execute()
    except Exception as exc:
        logging.error(f"자막 트랙 조회 실패 ({video_id}): {exc}")
        return TranscriptFetch(
            should_retry=True,
            error_message=f"자막 트랙 조회 실패 ({video_id}): {_short_error(exc)}",
        )

    language = _pick_caption_language(response.get("items") or [])
    if not language:
        return TranscriptFetch(
            should_retry=False,
            error_message=f"한국어/영어 자막 없음 ({video_id})",
        )
    return _fetch_with_supadata(video_id, language)


def get_transcript(video_id) -> TranscriptFetch:
    try:
        api = YouTubeTranscriptApi()
        srt = api.fetch(video_id=video_id, languages=["ko", "en"])
        text = " ".join(ent.text for ent in srt).strip()
        if not text:
            return TranscriptFetch(
                should_retry=False,
                error_message=f"자막이 비어 있습니다 ({video_id})",
            )
        return TranscriptFetch(text=text)
    except _PERMANENT_TRANSCRIPT_ERRORS as exc:
        error_message = f"스크립트 추출 오류 ({video_id}): {type(exc).__name__}: {_short_error(exc)}"
        logging.error(error_message)
        return TranscriptFetch(should_retry=False, error_message=error_message)
    except Exception as exc:
        return _fallback_transcript(video_id, exc)
