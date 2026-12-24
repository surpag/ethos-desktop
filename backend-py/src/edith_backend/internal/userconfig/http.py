"""用户设置与供应商密钥的 HTTP 边界。

对应 Go 版 internal/userconfig/settings_http.go + routes.go。
"""

from __future__ import annotations

from fastapi import APIRouter

from ..http_utils import EDITHError
from ..memory.recall import ALLOWED_MODES, BUDGET_MAX_CHARS, BUDGET_MIN_CHARS, MODE_AUTO
from ..permissions.policy import InvalidLevelValue, parse_level, parse_level_input
from .gitcredentials import GitCredentials
from .providers import Providers
from .settings import Settings
from .types import (
    AgentSettings,
    GitCredentialRequest,
    GitCredentialsResponse,
    MemorySettingsRequest,
    MemorySettingsResponse,
    PermissionLevelRequest,
    PermissionLevelResponse,
    ProviderCredentialState,
    SettingsRequest,
    SettingsResponse,
)


class HTTP:
    """userconfig 对 Web BFF 公开的 HTTP 能力（对应 Go 版 settings_http.go 的 HTTP struct）。"""

    def __init__(
        self,
        settings: Settings,
        providers: Providers,
        git_credentials: GitCredentials,
        default_model_id: str,
    ) -> None:
        self.settings = settings
        self.providers = providers
        self.git_credentials = git_credentials
        self.default_model_id = default_model_id
        self.router = self._build_router()

    async def _write_settings(self, user_id: str) -> SettingsResponse:
        agent_settings = await self.settings.load(user_id)
        statuses = await self.providers.list_statuses(user_id)
        provider_states = [
            ProviderCredentialState(
                provider_id=status.provider_id,
                has_api_key=status.has_api_key,
            )
            for status in statuses
        ]
        model_id = agent_settings.default_model_id or self.default_model_id
        # 读接口给**生效值**而不是原始值：库里可能是空串或脏数据，前端不该
        # 自己实现一遍「空 = 默认、非法 = 只读」这套降级规则。
        level, _ = parse_level(agent_settings.permission_level)
        # 记忆模式同理给生效值：库里空串意味着「没设置过」，语义等于 auto。
        memory_mode = agent_settings.memory_mode.strip() or MODE_AUTO
        return SettingsResponse(
            personality=agent_settings.personality,
            default_model_id=model_id,
            timezone=agent_settings.timezone,
            git_author_name=agent_settings.git_author_name,
            git_author_email=agent_settings.git_author_email,
            permission_level=str(level),
            memory_mode=memory_mode,
            memory_budget_chars=max(0, int(agent_settings.memory_budget_chars)),
            providers=provider_states,
        )

    def _build_router(self) -> APIRouter:
        router = APIRouter()

        @router.get("/internal/user-settings", response_model=SettingsResponse)
        async def get_settings(userId: str = "") -> SettingsResponse:
            if not userId.strip():
                raise EDITHError(400, "invalid_request", "userId is required")
            return await self._write_settings(userId)

        @router.put("/internal/user-settings", response_model=SettingsResponse)
        async def save_settings(body: SettingsRequest) -> SettingsResponse:
            user_id = body.user_id.strip()
            model_id = body.default_model_id.strip()
            if not user_id or not model_id:
                raise EDITHError(400, "invalid_request", "userId and defaultModelId are required")

            # 供应商密钥：api_key 为空字符串视为「不覆盖」，转为 None。
            credentials: list[tuple[str, str | None]] = []
            for provider in body.providers:
                provider_id = provider.provider_id.strip()
                if not provider_id:
                    raise EDITHError(400, "invalid_request", "providerId is required")
                api_key = provider.api_key
                if api_key is not None:
                    api_key = api_key.strip() or None
                credentials.append((provider_id, api_key))

            # 记忆设置不在这份请求体里：先取回现值原样带上，否则 `save()` 会用
            # 默认值覆盖——用户刚关掉的自动抽取会在改人格时被悄悄打开。
            current = await self.settings.load(user_id)
            await self.settings.save(
                user_id,
                AgentSettings(
                    personality=body.personality.strip(),
                    default_model_id=model_id,
                    timezone=body.timezone.strip(),
                    git_author_name=body.git_author_name.strip(),
                    git_author_email=body.git_author_email.strip(),
                    permission_level=body.permission_level.strip(),
                    memory_mode=current.memory_mode,
                    memory_budget_chars=current.memory_budget_chars,
                ),
            )
            await self.providers.save(user_id, credentials)
            return await self._write_settings(user_id)

        @router.put(
            "/internal/user-settings/permission-level",
            response_model=PermissionLevelResponse,
        )
        async def save_permission_level(
            body: PermissionLevelRequest,
        ) -> PermissionLevelResponse:
            """只改用户级执行档位。

            存在的理由：聊天页输入框旁边的档位菜单要能在「没有工作区」时改全局档，
            而整份设置接口要求 personality / defaultModelId / providers 全套字段——
            为了一个下拉去回写整份设置，等于给这条路径一个顺手冲掉别的字段的机会。

            非法值 400（`parse_level_input`），不静默降级：写侧静默降级会让用户
            以为「完全」存住了，实际库里是只读。
            """
            user_id = body.user_id.strip()
            if not user_id:
                raise EDITHError(400, "invalid_request", "userId is required")
            try:
                level = parse_level_input(body.permission_level)
            except InvalidLevelValue as exc:
                raise EDITHError(
                    400,
                    "invalid_permission_level",
                    "permissionLevel 只能是 read_only / approval / full 或空",
                ) from exc
            await self.settings.save_permission_level(user_id, level)
            return PermissionLevelResponse(permission_level=level)

        @router.put(
            "/internal/user-settings/memory",
            response_model=MemorySettingsResponse,
        )
        async def save_memory_settings(
            body: MemorySettingsRequest,
        ) -> MemorySettingsResponse:
            """只改记忆模式与注入预算。

            模式非法一律 400，**不降级成 auto**：用户以为关掉了自动抽取，实际
            每轮还在后台跑一次 Judge——那是既花钱又看不见的行为，只能靠报错挡住。
            """
            user_id = body.user_id.strip()
            if not user_id:
                raise EDITHError(400, "invalid_request", "userId is required")
            mode = body.memory_mode.strip() or MODE_AUTO
            if mode not in ALLOWED_MODES:
                raise EDITHError(
                    400,
                    "invalid_memory_mode",
                    "memoryMode 只能是 auto / manual / off",
                )
            budget = int(body.memory_budget_chars)
            if budget != 0 and not (BUDGET_MIN_CHARS <= budget <= BUDGET_MAX_CHARS):
                raise EDITHError(
                    400,
                    "invalid_memory_budget",
                    f"memoryBudgetChars 需为 0 或 {BUDGET_MIN_CHARS}-{BUDGET_MAX_CHARS}",
                )
            await self.settings.save_memory(user_id, mode, budget)
            return MemorySettingsResponse(memory_mode=mode, memory_budget_chars=budget)

        @router.get("/internal/git-credentials", response_model=GitCredentialsResponse)
        async def get_git_credentials(userId: str = "") -> GitCredentialsResponse:
            if not userId.strip():
                raise EDITHError(400, "invalid_request", "userId is required")
            connected = await self.git_credentials.list_connected(userId)
            return GitCredentialsResponse(connected=connected)

        @router.put("/internal/git-credentials", response_model=GitCredentialsResponse)
        async def save_git_credential(body: GitCredentialRequest) -> GitCredentialsResponse:
            user_id = body.user_id.strip()
            if not user_id:
                raise EDITHError(400, "invalid_request", "userId is required")
            try:
                await self.git_credentials.save(user_id, body.provider, body.token)
            except ValueError as exc:
                raise EDITHError(400, "invalid_request", str(exc)) from exc
            connected = await self.git_credentials.list_connected(user_id)
            return GitCredentialsResponse(connected=connected)

        @router.delete("/internal/git-credentials", response_model=GitCredentialsResponse)
        async def delete_git_credential(
            userId: str = "", provider: str = "github"
        ) -> GitCredentialsResponse:
            if not userId.strip():
                raise EDITHError(400, "invalid_request", "userId is required")
            await self.git_credentials.delete(userId, provider)
            connected = await self.git_credentials.list_connected(userId)
            return GitCredentialsResponse(connected=connected)

        return router
