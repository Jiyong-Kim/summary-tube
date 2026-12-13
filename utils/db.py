import os
import logging
from typing import Dict, List, Optional, Any
from supabase import Client, create_client
from datetime import datetime, timezone

_supabase: Optional[Client] = None
_secrets_cache: Dict[str, str] = {}


def get_supabase() -> Client:
    global _supabase
    if _supabase is None:
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_KEY")
        logging.info("SUPABASE_URL=%s", url or "(not set)")
        if key:
            prefix = key.split("_")
            key_kind = "_".join(prefix[:2]) if len(prefix) >= 2 else key[:12]
            logging.info(
                "SUPABASE_KEY kind=%s len=%s preview=%s...%s",
                key_kind,
                len(key),
                key[:8],
                key[-4:] if len(key) > 12 else "",
            )
        else:
            logging.info("SUPABASE_KEY=(not set)")
        if not url or not key:
            raise ValueError("SUPABASE_URL 또는 SUPABASE_KEY가 설정되지 않았습니다!")
        _supabase = create_client(url, key)

    return _supabase


def get_code(code: str) -> Optional[str]:
    # 1. 캐시 확인
    if code in _secrets_cache:
        return _secrets_cache[code]

    logging.info(f"code : {code}")
    try:
        supabase = get_supabase()
        response = supabase.table("ys_codes").select("value").eq("code", code).execute()

        # 데이터가 있는지 확인
        if response.data and len(response.data) > 0:
            _secrets_cache[code] = response.data[0].get("value")  # 캐시에 저장
            return response.data[0].get("value")
        
        logging.info( "return getCode : None" )
        return None

    except Exception as e:
        logging.error(f"Supabase 조회 중 오류 발생: {e}", exc_info=True)
        return None


def update_code(code_key, value):
    """
    DB의 ys_codes 테이블에서 code_key에 해당하는 value를 업데이트합니다.
    데이터가 없으면 새로 삽입합니다.
    """
    try:
        # 데이터 업데이트/삽입 (Upsert)
        supabase = get_supabase()
        response = (
            supabase.table("ys_codes")
            .upsert({"code": code_key, "value": value})
            .execute()
        )

        # 캐시도 함께 업데이트하여 정합성 유지
        _secrets_cache[code_key] = value

        return response
    except Exception as e:
        logging.error(f"DB 업데이트 오류 (코드: {code_key}): {e}")
        return None


def get_channels():
    supabase = get_supabase()
    response = (
        supabase.table("ys_channels")
        .select("channel_id, uploads_playlist_id")
        .execute()
    )
    return response.data


def update_channel_uploads_id(channel_id, uploads_id, channel_title):
    try:
        supabase = get_supabase()
        response = (
            supabase.table("ys_channels")
            .update({"uploads_playlist_id": uploads_id, "name": channel_title})
            .eq("channel_id", channel_id)
            .execute()
        )

        # 성공 여부 확인
        if response.data:
            logging.info(f"Successfully updated channel: {channel_id}")
        return response
    except Exception as e:
        logging.error(f"Failed to update channel {channel_id}: {e}")
        return None


def is_video_exists(video_id: str) -> bool:
    try:
        supabase = get_supabase()
        response = (
            supabase.table("ys_videos")
            .select("video_id")
            .eq("video_id", video_id)
            .execute()
        )
        return response.data is not None and len(response.data) > 0
    except Exception as e:
        logging.error(f"비디오 존재 여부 확인 오류 (ID: {video_id}): {e}")
        return False


def is_video_unprocessed(video_id: str) -> bool:
    try:
        supabase = get_supabase()
        response = (
            supabase.table("ys_videos")
            .select("video_id")
            .eq("video_id", video_id)
            .eq("should_retry", True)
            .execute()
        )

        return response.data is not None and len(response.data) > 0
    except Exception as e:
        logging.error(f"미처리 비디오 확인 오류 (ID: {video_id}): {e}")
        return False


def get_video_script(video_id: str) -> Optional[str]:
    try:
        supabase = get_supabase()
        response = (
            supabase.table("ys_videos")
            .select("script")
            .eq("video_id", video_id)
            .limit(1)
            .execute()
        )
        if not response.data:
            return None
        script = response.data[0].get("script")
        if isinstance(script, str) and script.strip():
            return script
        return None
    except Exception as e:
        message = str(e)
        logging.error(f"스크립트 조회 오류 (ID: {video_id}): {e}")
        if "42703" in message or ("script" in message and "does not exist" in message):
            logging.error("ys_videos.script 컬럼이 없습니다. resources/query.sql의 ALTER TABLE을 먼저 실행하세요.")
            return None
        raise


def get_video_list() -> List[str]:
    try:
        supabase = get_supabase()
        response = (
            supabase.table("ys_videos")
            .select("video_id")
            .eq("should_retry", True)
            .execute()
        )
        # response.data에서 video_id 값만 바로 추출
        return [item["video_id"] for item in response.data] if response.data else []

    except Exception as e:
        logging.error(f"재시도 비디오 ID 조회 중 오류 발생: {e}")
        return []


def upsert_videos(
                video_id: str,
                is_posted: bool,
                error_message: str = None,
                title: str = None,
                channel_id: str = None,
                should_retry: bool = None,
                description: str = None,
                script: str = None,
                clear_error: bool = False,
            ):
    try:
        supabase = get_supabase()
        logging.info(f"video_id: {video_id}")
        # 넘기지 않은 값은 기존 행을 유지한다. 스크립트를 나중에 지우지 않기 위함.
        data_to_upsert = {
            "video_id": video_id,
            "is_posted": is_posted,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if title is not None:
            data_to_upsert["title"] = title
        if description is not None:
            data_to_upsert["description"] = description
        if should_retry is not None:
            data_to_upsert["should_retry"] = should_retry
        if channel_id is not None:
            data_to_upsert["channel_id"] = channel_id
        if script is not None:
            data_to_upsert["script"] = script
        if is_posted or clear_error:
            data_to_upsert["error_message"] = None
        elif error_message is not None:
            data_to_upsert["error_message"] = error_message

        response = supabase.table("ys_videos").upsert(data_to_upsert).execute()
        return response

    except Exception as e:
        logging.error(f"비디오 상태 업데이트 중 오류 발생 (ID: {video_id}): {e}")
        return None
