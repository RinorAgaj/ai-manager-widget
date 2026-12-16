"""Hard provider boundaries.

Cross-provider copy, move, import-as-native and conversion do not exist in
AI Manager. Every write-capable entry point calls these checks *before* any
filesystem access, so the refusal holds no matter which UI surface, keyboard
action, drag/drop or persisted job requested it.
"""
from core.config import CLAUDE_KEY, PROFILES, PROVIDER_CLAUDE, PROVIDER_CODEX, provider_of


class CrossProviderError(ValueError):
    pass


def assert_codex_to_codex(source_profile: str, target_profile: str) -> None:
    for key in (source_profile, target_profile):
        if key == CLAUDE_KEY or provider_of(key) != PROVIDER_CODEX or key not in PROFILES:
            raise CrossProviderError('Cross-provider transfer is not supported. Claude and Codex conversations '
                                     'can only be opened by their own client.')


def copy_targets(provider: str, profile_key: str):
    """Destinations offered in menus: same provider only (Codex-to-Codex)."""
    if provider != PROVIDER_CODEX or profile_key not in PROFILES:
        return []
    return [key for key in PROFILES if key != profile_key]


def assert_session_matches(provider: str, profile_key: str) -> None:
    """A session reference must name a profile that belongs to its provider."""
    if provider == PROVIDER_CLAUDE and provider_of(profile_key) == PROVIDER_CLAUDE:
        return
    if provider == PROVIDER_CODEX and profile_key in PROFILES:
        return
    raise CrossProviderError('Session provider and profile do not match.')
