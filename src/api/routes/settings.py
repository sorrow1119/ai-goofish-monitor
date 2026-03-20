"""
设置管理路由
"""
import json
import os
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.dependencies import get_process_service
from src.infrastructure.config.env_manager import env_manager
from src.infrastructure.config.settings import (
    AISettings,
    reload_settings,
    scraper_settings,
)
from src.services.ai_request_compat import (
    CHAT_COMPLETIONS_API_MODE,
    RESPONSES_API_MODE,
    build_ai_request_params,
    create_ai_response_sync,
    is_responses_api_unsupported_error,
)
from src.services.ai_response_parser import extract_ai_response_content
from src.services.notification_config_service import (
    NotificationSettingsValidationError,
    build_configured_channels,
    build_notification_settings_response,
    build_notification_status_flags,
    load_notification_settings,
    model_dump,
    prepare_notification_settings_update,
)
from src.services.notification_service import build_notification_service
from src.services.process_service import ProcessService


router = APIRouter(prefix="/api/settings", tags=["settings"])
AI_TEST_PROMPT = "Reply with OK only."
AI_TEST_MAX_OUTPUT_TOKENS = 32


def _reload_env() -> None:
    load_dotenv(dotenv_path=env_manager.env_file, override=True)
    reload_settings()


def _env_bool(key: str, default: bool = False) -> bool:
    value = env_manager.get_value(key)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(key: str, default: int) -> int:
    value = env_manager.get_value(key)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _normalize_bool_value(value: bool) -> str:
    return "true" if value else "false"


class NotificationSettingsModel(BaseModel):
    """通知设置模型"""

    NTFY_TOPIC_URL: Optional[str] = None
    GOTIFY_URL: Optional[str] = None
    GOTIFY_TOKEN: Optional[str] = None
    BARK_URL: Optional[str] = None
    WX_BOT_URL: Optional[str] = None
    TELEGRAM_BOT_TOKEN: Optional[str] = None
    TELEGRAM_CHAT_ID: Optional[str] = None
    WEBHOOK_URL: Optional[str] = None
    WEBHOOK_METHOD: Optional[str] = None
    WEBHOOK_HEADERS: Optional[str] = None
    WEBHOOK_CONTENT_TYPE: Optional[str] = None
    WEBHOOK_QUERY_PARAMETERS: Optional[str] = None
    WEBHOOK_BODY: Optional[str] = None
    PCURL_TO_MOBILE: Optional[bool] = None


class NotificationTestRequest(BaseModel):
    """通知测试请求"""

    channel: Optional[str] = None
    settings: NotificationSettingsModel = Field(default_factory=NotificationSettingsModel)


class AIPlatformModel(BaseModel):
    """单个平台配置"""

    name: str
    base_url: str
    model_name: str
    # Empty or missing means "do not overwrite stored secret"
    api_key: Optional[str] = None


class AISettingsModel(BaseModel):
    """AI设置模型（兼容旧版 OPENAI_* 字段与新版多平台字段）"""

    OPENAI_API_KEY: Optional[str] = None
    OPENAI_BASE_URL: Optional[str] = None
    OPENAI_MODEL_NAME: Optional[str] = None
    platforms: Optional[List[AIPlatformModel]] = None
    AI_PLATFORM_FAILOVER_TIMEOUT_SEC: Optional[int] = None
    SKIP_AI_ANALYSIS: Optional[bool] = None
    PROXY_URL: Optional[str] = None


def _load_ai_platforms_from_env() -> List[Dict[str, Any]]:
    """
    从环境变量读取 AI 平台列表（包含 api_key）。

    支持 AI_PLATFORMS_JSON 或回退 OPENAI_*。
    """
    raw = env_manager.get_value("AI_PLATFORMS_JSON", "")
    raw = raw.strip() if raw else ""
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []

        if isinstance(parsed, dict):
            parsed = parsed.get("platforms") or []
        if not isinstance(parsed, list):
            return []

        result: List[Dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            base_url = str(item.get("base_url") or "").strip()
            model_name = str(item.get("model_name") or "").strip()
            api_key = item.get("api_key")
            if not name:
                name = "platform"
            if not base_url or not model_name:
                continue
            result.append(
                {
                    "name": name,
                    "base_url": base_url,
                    "model_name": model_name,
                    "api_key": api_key if api_key not in {"", None} else "",
                }
            )
        return result

    # legacy fallback
    base_url = env_manager.get_value("OPENAI_BASE_URL", "") or ""
    model_name = env_manager.get_value("OPENAI_MODEL_NAME", "") or ""
    api_key = env_manager.get_value("OPENAI_API_KEY", "") or ""
    if base_url and model_name:
        return [
            {
                "name": "default",
                "base_url": base_url,
                "model_name": model_name,
                "api_key": api_key,
            }
        ]
    return []


def _merge_platforms(
    submitted: List[AIPlatformModel],
    existing: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """将提交的配置与已有配置合并，避免覆盖已存的密钥。"""
    existing_by_name = {p.get("name"): p for p in existing if isinstance(p, dict)}

    merged: List[Dict[str, Any]] = []
    for p in submitted:
        base = existing_by_name.get(p.name) or {}

        api_key_value = p.api_key
        # key leave blank => keep stored secret
        if api_key_value is None or str(api_key_value).strip() == "":
            api_key_value = base.get("api_key") or ""

        merged.append(
            {
                "name": p.name,
                "base_url": p.base_url,
                "model_name": p.model_name,
                "api_key": api_key_value,
            }
        )
    return merged


class RotationSettingsModel(BaseModel):
    ACCOUNT_ROTATION_ENABLED: Optional[bool] = None
    ACCOUNT_ROTATION_MODE: Optional[str] = None
    ACCOUNT_ROTATION_RETRY_LIMIT: Optional[int] = None
    ACCOUNT_BLACKLIST_TTL: Optional[int] = None
    ACCOUNT_STATE_DIR: Optional[str] = None
    PROXY_ROTATION_ENABLED: Optional[bool] = None
    PROXY_ROTATION_MODE: Optional[str] = None
    PROXY_POOL: Optional[str] = None
    PROXY_ROTATION_RETRY_LIMIT: Optional[int] = None
    PROXY_BLACKLIST_TTL: Optional[int] = None


@router.get("/notifications")
async def get_notification_settings():
    return build_notification_settings_response(load_notification_settings())


@router.put("/notifications")
async def update_notification_settings(settings: NotificationSettingsModel):
    try:
        updates, deletions, merged_settings = prepare_notification_settings_update(
            model_dump(settings, exclude_unset=True),
            load_notification_settings(),
        )
    except NotificationSettingsValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    success = env_manager.apply_changes(updates=updates, deletions=deletions)
    if not success:
        raise HTTPException(status_code=500, detail="更新通知设置失败")

    _reload_env()
    return {
        "message": "通知设置已成功更新",
        "configured_channels": build_configured_channels(merged_settings),
    }


@router.post("/notifications/test")
async def test_notification_settings(payload: NotificationTestRequest):
    try:
        _, _, merged_settings = prepare_notification_settings_update(
            model_dump(payload.settings, exclude_unset=True),
            load_notification_settings(),
        )
    except NotificationSettingsValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    service = build_notification_service(merged_settings)
    if not service.clients:
        raise HTTPException(status_code=422, detail="请至少配置一个可用的通知渠道")

    results = await service.send_test_notification()
    if payload.channel:
        if payload.channel not in results:
            raise HTTPException(
                status_code=422,
                detail=f"渠道 {payload.channel} 未配置或不受支持",
            )
        results = {payload.channel: results[payload.channel]}

    return {
        "message": "测试通知已执行",
        "results": results,
    }


@router.get("/rotation")
async def get_rotation_settings():
    return {
        "ACCOUNT_ROTATION_ENABLED": _env_bool("ACCOUNT_ROTATION_ENABLED", False),
        "ACCOUNT_ROTATION_MODE": env_manager.get_value("ACCOUNT_ROTATION_MODE", "per_task"),
        "ACCOUNT_ROTATION_RETRY_LIMIT": _env_int("ACCOUNT_ROTATION_RETRY_LIMIT", 2),
        "ACCOUNT_BLACKLIST_TTL": _env_int("ACCOUNT_BLACKLIST_TTL", 300),
        "ACCOUNT_STATE_DIR": env_manager.get_value("ACCOUNT_STATE_DIR", "state"),
        "PROXY_ROTATION_ENABLED": _env_bool("PROXY_ROTATION_ENABLED", False),
        "PROXY_ROTATION_MODE": env_manager.get_value("PROXY_ROTATION_MODE", "per_task"),
        "PROXY_POOL": env_manager.get_value("PROXY_POOL", ""),
        "PROXY_ROTATION_RETRY_LIMIT": _env_int("PROXY_ROTATION_RETRY_LIMIT", 2),
        "PROXY_BLACKLIST_TTL": _env_int("PROXY_BLACKLIST_TTL", 300),
    }


@router.put("/rotation")
async def update_rotation_settings(settings: RotationSettingsModel):
    updates = {}
    payload = model_dump(settings, exclude_unset=True)
    for key, value in payload.items():
        if isinstance(value, bool):
            updates[key] = _normalize_bool_value(value)
        else:
            updates[key] = str(value)
    success = env_manager.update_values(updates)
    if not success:
        raise HTTPException(status_code=500, detail="更新轮换设置失败")
    _reload_env()
    return {"message": "轮换设置已成功更新"}


@router.get("/status")
async def get_system_status(
    process_service: ProcessService = Depends(get_process_service),
):
    state_file = "xianyu_state.json"
    login_state_exists = os.path.exists(state_file)
    env_file_exists = os.path.exists(env_manager.env_file)
    openai_api_key = env_manager.get_value("OPENAI_API_KEY", "")
    openai_base_url = env_manager.get_value("OPENAI_BASE_URL", "")
    openai_model_name = env_manager.get_value("OPENAI_MODEL_NAME", "")
    ai_settings = AISettings()
    notification_settings = load_notification_settings()
    running_task_ids = [
        task_id
        for task_id, process in process_service.processes.items()
        if process and process.returncode is None
    ]

    return {
        "ai_configured": ai_settings.is_configured(),
        "notification_configured": notification_settings.has_any_notification_enabled(),
        "headless_mode": scraper_settings.run_headless,
        "running_in_docker": scraper_settings.running_in_docker,
        "scraper_running": len(running_task_ids) > 0,
        "running_task_ids": running_task_ids,
        "login_state_file": {
            "exists": login_state_exists,
            "path": state_file,
        },
        "env_file": {
            "exists": env_file_exists,
            "openai_api_key_set": bool(openai_api_key),
            "openai_base_url_set": bool(openai_base_url),
            "openai_model_name_set": bool(openai_model_name),
            **build_notification_status_flags(notification_settings),
        },
        "configured_notification_channels": build_configured_channels(notification_settings),
    }


@router.get("/ai")
async def get_ai_settings():
    ai_settings = AISettings()
    platforms = ai_settings.get_platforms()
    return {
        "platforms": [
            {
                "name": p.name,
                "base_url": p.base_url,
                "model_name": p.model_name,
                "api_key_set": bool(p.api_key),
            }
            for p in platforms
        ],
        "AI_PLATFORM_FAILOVER_TIMEOUT_SEC": ai_settings.platform_failover_timeout_sec,
        "SKIP_AI_ANALYSIS": ai_settings.skip_analysis,
        "PROXY_URL": env_manager.get_value("PROXY_URL", "") or "",
    }


@router.put("/ai")
async def update_ai_settings(settings: AISettingsModel):
    existing_platforms = _load_ai_platforms_from_env()
    updates: Dict[str, str] = {}

    # New multi-platform update path
    if settings.platforms is not None:
        submitted = settings.platforms
        if not submitted:
            raise HTTPException(status_code=400, detail="platforms 不能为空")

        merged = _merge_platforms(submitted, existing_platforms)
        updates["AI_PLATFORMS_JSON"] = json.dumps(merged, ensure_ascii=False)

        # Keep legacy OPENAI_* in sync with the first platform (compatibility)
        first = merged[0]
        updates["OPENAI_BASE_URL"] = str(first.get("base_url") or "")
        updates["OPENAI_MODEL_NAME"] = str(first.get("model_name") or "")
        updates["OPENAI_API_KEY"] = str(first.get("api_key") or "")

    else:
        # Legacy update path
        if settings.OPENAI_API_KEY is not None:
            updates["OPENAI_API_KEY"] = settings.OPENAI_API_KEY
        if settings.OPENAI_BASE_URL is not None:
            updates["OPENAI_BASE_URL"] = settings.OPENAI_BASE_URL
        if settings.OPENAI_MODEL_NAME is not None:
            updates["OPENAI_MODEL_NAME"] = settings.OPENAI_MODEL_NAME

        # Also populate AI_PLATFORMS_JSON for consistency
        base_url = (
            updates.get("OPENAI_BASE_URL")
            or env_manager.get_value("OPENAI_BASE_URL", "")
            or ""
        )
        model_name = (
            updates.get("OPENAI_MODEL_NAME")
            or env_manager.get_value("OPENAI_MODEL_NAME", "")
            or ""
        )
        api_key = (
            updates.get("OPENAI_API_KEY")
            or env_manager.get_value("OPENAI_API_KEY", "")
            or ""
        )
        if base_url and model_name:
            updates["AI_PLATFORMS_JSON"] = json.dumps(
                [
                    {
                        "name": "default",
                        "api_key": api_key,
                        "base_url": base_url,
                        "model_name": model_name,
                    }
                ],
                ensure_ascii=False,
            )

    if settings.AI_PLATFORM_FAILOVER_TIMEOUT_SEC is not None:
        updates["AI_PLATFORM_FAILOVER_TIMEOUT_SEC"] = str(
            int(settings.AI_PLATFORM_FAILOVER_TIMEOUT_SEC)
        )
    if settings.SKIP_AI_ANALYSIS is not None:
        updates["SKIP_AI_ANALYSIS"] = str(settings.SKIP_AI_ANALYSIS).lower()
    if settings.PROXY_URL is not None:
        updates["PROXY_URL"] = settings.PROXY_URL

    success = env_manager.update_values(updates)
    if not success:
        raise HTTPException(status_code=500, detail="更新AI设置失败")
    _reload_env()
    return {"message": "AI设置已成功更新"}


@router.post("/ai/test")
async def test_ai_settings(settings: dict):
    """测试AI模型设置是否有效"""
    try:
        from openai import OpenAI
        import httpx

        # New multi-platform test payload
        platforms_payload = settings.get("platforms")
        platform_name = settings.get("platform_name") or settings.get("platformName")

        if isinstance(platforms_payload, list) and platforms_payload:
            submitted_platforms = [
                AIPlatformModel(**p) for p in platforms_payload if isinstance(p, dict)
            ]
            existing_platforms = _load_ai_platforms_from_env()
            merged_platforms = _merge_platforms(submitted_platforms, existing_platforms)

            chosen: Optional[Dict[str, Any]] = None
            if platform_name:
                for p in merged_platforms:
                    if p.get("name") == platform_name:
                        chosen = p
                        break
            chosen = chosen or (merged_platforms[0] if merged_platforms else None)

            if not chosen:
                raise ValueError("未找到可测试的平台配置")

            api_key = str(chosen.get("api_key") or "")
            base_url = str(chosen.get("base_url") or "")
            model_name = str(chosen.get("model_name") or "")
        else:
            # Legacy test payload
            stored_api_key = env_manager.get_value("OPENAI_API_KEY", "") or ""
            submitted_api_key = settings.get("OPENAI_API_KEY", "") or ""
            api_key = submitted_api_key or stored_api_key

            base_url = settings.get("OPENAI_BASE_URL", "") or ""
            model_name = settings.get("OPENAI_MODEL_NAME", "") or ""

        client_params = {
            "api_key": api_key,
            "base_url": base_url,
            "timeout": httpx.Timeout(30.0),
        }

        proxy_url = (
            settings.get("PROXY_URL")
            or env_manager.get_value("PROXY_URL", "")
            or ""
        )
        if proxy_url:
            client_params["http_client"] = httpx.Client(proxy=proxy_url)

        client = OpenAI(**client_params)
        messages = [{"role": "user", "content": AI_TEST_PROMPT}]
        api_mode = RESPONSES_API_MODE

        try:
            response = create_ai_response_sync(
                client,
                api_mode,
                build_ai_request_params(
                    api_mode,
                    model=model_name,
                    messages=messages,
                    max_output_tokens=AI_TEST_MAX_OUTPUT_TOKENS,
                ),
            )
        except Exception as exc:
            if not is_responses_api_unsupported_error(exc):
                raise
            api_mode = CHAT_COMPLETIONS_API_MODE
            response = create_ai_response_sync(
                client,
                api_mode,
                build_ai_request_params(
                    api_mode,
                    model=model_name,
                    messages=messages,
                    max_output_tokens=AI_TEST_MAX_OUTPUT_TOKENS,
                ),
            )

        return {
            "success": True,
            "message": "AI模型连接测试成功！",
            "response": extract_ai_response_content(response),
        }
    except Exception as exc:
        return {
            "success": False,
            "message": f"AI模型连接测试失败: {exc}",
        }
