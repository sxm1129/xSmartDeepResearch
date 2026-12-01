"""Settings API 路由"""

from fastapi import APIRouter, HTTPException, Header, Depends
from src.utils.logger import logger
import asyncio
import httpx
import time
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from config import settings

router = APIRouter(prefix="/settings", tags=["Settings"])

# In-memory cache for models
_models_cache = {
    "data": [],
    "expiry": 0
}
CACHE_TTL = 3600  # 1 hour


# AUDIT S2 fix: admin API key auth for settings mutation
async def verify_admin_key(x_admin_key: Optional[str] = Header(None)):
    """Verify admin API key for protected endpoints.
    When ADMIN_API_KEY env var is empty, auth is disabled (dev mode).
    """
    if settings.admin_api_key and x_admin_key != settings.admin_api_key:
        raise HTTPException(status_code=403, detail="Invalid or missing X-Admin-Key")


class SettingsUpdate(BaseModel):
    model_name: Optional[str] = None
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_iterations: Optional[int] = None
    max_context_tokens: Optional[int] = None
    # API Keys (optional updates)
    openrouter_api_key: Optional[str] = None
    serper_api_key: Optional[str] = None
    jina_api_key: Optional[str] = None
    
class SettingsResponse(BaseModel):
    model_name: str
    temperature: float
    top_p: float
    max_iterations: int
    max_context_tokens: int
    # Do not return full keys for security
    openrouter_api_key_masked: str
    serper_api_key_masked: str
    jina_api_key_masked: str

def mask_key(key: str) -> str:
    if not key or len(key) < 8:
        return "****"
    return f"{key[:3]}****{key[-4:]}"

@router.get("", response_model=SettingsResponse)
async def get_settings():
    """获取当前系统设置"""
    return SettingsResponse(
        model_name=settings.effective_model_name,
        temperature=settings.temperature,
        top_p=settings.top_p,
        max_iterations=settings.max_llm_call_per_run,
        max_context_tokens=settings.max_context_tokens,
        openrouter_api_key_masked=mask_key(settings.effective_api_key),
        serper_api_key_masked=mask_key(settings.serper_api_key),
        jina_api_key_masked=mask_key(settings.jina_api_key)
    )

@router.post("", response_model=SettingsResponse, dependencies=[Depends(verify_admin_key)])
async def update_settings(update: SettingsUpdate):
    """更新系统设置 (运行时更新 + 持久化)"""
    global _models_cache
    from src.api.dependencies import get_session_manager
    session_manager = get_session_manager()
    
    if update.model_name is not None:
        settings.model_name = update.model_name
        settings.llm_model = update.model_name
        await asyncio.to_thread(session_manager.save_setting, "model_name", update.model_name)
        await asyncio.to_thread(session_manager.save_setting, "llm_model", update.model_name)
    if update.temperature is not None:
        settings.temperature = update.temperature
        await asyncio.to_thread(session_manager.save_setting, "temperature", str(update.temperature))
    if update.top_p is not None:
        settings.top_p = update.top_p
        await asyncio.to_thread(session_manager.save_setting, "top_p", str(update.top_p))
    if update.max_iterations is not None:
        settings.max_llm_call_per_run = update.max_iterations
        await asyncio.to_thread(session_manager.save_setting, "max_llm_call_per_run", str(update.max_iterations))
    if update.max_context_tokens is not None:
        settings.max_context_tokens = update.max_context_tokens
        await asyncio.to_thread(session_manager.save_setting, "max_context_tokens", str(update.max_context_tokens))
        
    if update.openrouter_api_key:
        settings.llm_api_key = update.openrouter_api_key
        settings.openrouter_key = update.openrouter_api_key
        settings.api_key = update.openrouter_api_key
        await asyncio.to_thread(session_manager.save_setting, "llm_api_key", update.openrouter_api_key)
        await asyncio.to_thread(session_manager.save_setting, "openrouter_key", update.openrouter_api_key)
        await asyncio.to_thread(session_manager.save_setting, "api_key", update.openrouter_api_key)
        _models_cache = {"data": [], "expiry": 0}
        
    if update.serper_api_key:
        settings.serper_api_key = update.serper_api_key
        await asyncio.to_thread(session_manager.save_setting, "serper_api_key", update.serper_api_key)
        
    if update.jina_api_key:
        settings.jina_api_key = update.jina_api_key
        await asyncio.to_thread(session_manager.save_setting, "jina_api_key", update.jina_api_key)

    # AUDIT S11 fix: Clear client caches & reset agent singleton so new keys/models take effect immediately
    from src.api.dependencies import get_openai_client, get_summary_client
    import src.api.dependencies as deps
    get_openai_client.cache_clear()
    get_summary_client.cache_clear()
    deps._agent_instance = None
        
    return await get_settings()

@router.get("/models")
async def get_available_models():
    """从当前配置的 OpenAI 兼容 LLM/MaaS 端点获取可用模型列表"""
    global _models_cache
    
    # Check cache
    now = time.time()
    if _models_cache["data"] and now < _models_cache["expiry"]:
        return _models_cache["data"]

    fallback_models = [
        {"id": "lf/deepseek-v4.1-flash", "name": "lf/deepseek-v4.1-flash"},
        {"id": "lf/qwen4-max", "name": "lf/qwen4-max"},
        {"id": "lf/deepseek-v4-pro", "name": "lf/deepseek-v4-pro"},
        {"id": "lf/qwen3.8-flash", "name": "lf/qwen3.8-flash"},
    ]
    current_model = settings.effective_model_name
    if current_model and not any(m["id"] == current_model for m in fallback_models):
        fallback_models.insert(0, {"id": current_model, "name": current_model})

    api_key = settings.effective_api_key
    api_base = (settings.effective_api_base or "https://openrouter.ai/api/v1").rstrip("/")
    models_url = f"{api_base}/models"

    if not api_key or "your" in api_key:
        return fallback_models
        
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                models_url,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10.0
            )
            if response.status_code != 200:
                logger.warning(f"Models API ({models_url}) returned {response.status_code}")
                return fallback_models
            
            data = response.json()
            
            models = []
            for m in data.get("data", []):
                # Filter out non-text or inactive models when MaaS metadata is present
                if m.get("output_modality") and m.get("output_modality") != "text":
                    continue
                if m.get("status") and m.get("status") != "active":
                    continue
                model_id = m.get("id")
                if not model_id:
                    continue
                models.append({
                    "id": model_id,
                    "name": m.get("name") or m.get("model_name") or model_id,
                    "context_length": m.get("context_length") or m.get("max_context_tokens"),
                    "pricing": m.get("pricing") or m.get("price_model")
                })

            if not models:
                return fallback_models
            
            # Update cache
            _models_cache["data"] = models
            _models_cache["expiry"] = now + CACHE_TTL
            
            return models
    except Exception as e:
        logger.warning(f"Failed to fetch models from {models_url}: {e}")
        return fallback_models
